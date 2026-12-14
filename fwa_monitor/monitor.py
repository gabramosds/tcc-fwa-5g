"""Serviço de monitoramento de kits FWA: integra o GenieACS (ACS TR-069) ao Zabbix.

Funções:
  1. configura no GenieACS a provision e o preset que definem o intervalo de
     informe e atualizam os indicadores de rádio a cada sessão;
  2. cria no Zabbix o modelo "FWA Kit" (itens, gatilhos e macros) e registra
     automaticamente cada kit que se conecta ao ACS, com a equipe e o local do
     inventário (config/kits.yaml);
  3. consulta periodicamente a API NBI do GenieACS e, a cada novo informe de um
     kit, envia ao Zabbix RSRP, RSRQ, RSSI, tecnologia de acesso, estado da
     interface, endereço IPv4 e tempo ligado.
Os alarmes (kit sem informe, sinal fraco, nova sessão PDU, tecnologia diferente
de NR, interface inativa) são avaliados pelos gatilhos do Zabbix.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from urllib.parse import quote

import requests
import yaml

import zabbix

log = logging.getLogger("fwa-monitor")

NBI = os.environ.get("NBI_URL", "http://127.0.0.1:7557")
POLL = float(os.environ.get("POLL_SECONDS", "5"))
INTERVAL = int(os.environ.get("INFORM_INTERVAL", "60"))
NODATA_FACTOR = float(os.environ.get("NODATA_FACTOR", "2.5"))
RSRP_MIN = int(os.environ.get("RSRP_MIN", "-110"))
EVENT_LOG = os.environ.get("EVENT_LOG", "/data/monitor.jsonl")
PROVISION_FILE = os.environ.get("PROVISION_FILE", "/app/fwa-inform.js")

TEMPLATE = "FWA Kit"
GROUP = "Kits FWA"
P = "Device.Cellular.Interface.1."
FIELDS = {  # parâmetro TR-181 -> (chave Zabbix, nome, tipo de valor Zabbix)
    P + "RSRP": ("fwa.rsrp", "SS-RSRP (dBm)", 0),
    P + "RSRQ": ("fwa.rsrq", "SS-RSRQ (dB)", 0),
    P + "RSSI": ("fwa.rssi", "RSSI (dBm)", 0),
    P + "CurrentAccessTechnology": ("fwa.tech", "Tecnologia de acesso", 1),
    P + "Status": ("fwa.status", "Estado da interface celular", 1),
    "Device.IP.Interface.1.IPv4Address.1.IPAddress": ("fwa.ipv4", "Endereço IPv4", 1),
    "Device.DeviceInfo.UpTime": ("fwa.uptime", "Tempo ligado (s)", 3),
}
TRIGGERS = [  # (descrição, expressão, severidade 0-5, expressão de recuperação)
    ("{HOST.NAME}: kit sem informe ao ACS", "nodata(/FWA Kit/fwa.inform,{$FWA.NODATA})=1", 4, None),
    ("{HOST.NAME}: sinal fraco (SS-RSRP < {$FWA.RSRP.MIN} dBm)",
     "last(/FWA Kit/fwa.rsrp)<{$FWA.RSRP.MIN}", 3, "last(/FWA Kit/fwa.rsrp)>={$FWA.RSRP.MIN}+3"),
    ("{HOST.NAME}: nova sessão PDU (troca de endereço IPv4)", "change(/FWA Kit/fwa.ipv4)=1", 1, None),
    ("{HOST.NAME}: tecnologia de acesso diferente de NR", 'last(/FWA Kit/fwa.tech)<>"NR"', 3, None),
    ("{HOST.NAME}: interface celular inativa", 'last(/FWA Kit/fwa.status)<>"Up"', 4, None),
]


def nbi_get(path: str, **params):
    r = requests.get(f"{NBI}{path}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def value(doc: dict, path: str):
    node = doc
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return None
    return node.get("_value") if isinstance(node, dict) else None


def iso_to_epoch(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class Monitor:
    def __init__(self):
        with open(os.environ.get("KITS_FILE", "/app/kits.yaml"), encoding="utf8") as f:
            self.inventory = {k["serial"]: k for k in yaml.safe_load(f)["kits"]}
        self.server = os.environ.get("ZABBIX_SERVER", "127.0.0.1")
        self.last_seen: dict[str, str] = {}
        self.hosts: dict[str, str] = {}
        os.makedirs(os.path.dirname(EVENT_LOG), exist_ok=True)
        self.events = open(EVENT_LOG, "a", buffering=1, encoding="utf8")

    # ------------------------------------------------------------ configuração
    def setup_genieacs(self):
        with open(PROVISION_FILE, encoding="utf8") as f:
            requests.put(f"{NBI}/provisions/fwa-inform", data=f.read().encode(), timeout=30).raise_for_status()
        preset = {"weight": 0, "channel": "fwa", "events": {}, "precondition": "",
                  "configurations": [{"type": "provision", "name": "fwa-inform", "args": [INTERVAL]}]}
        requests.put(f"{NBI}/presets/fwa", json=preset, timeout=30).raise_for_status()
        log.info("GenieACS: provision fwa-inform e preset fwa (intervalo de informe %d s)", INTERVAL)

    def connect_zabbix(self):
        while True:
            try:
                self.z = zabbix.ZabbixAPI(os.environ["ZABBIX_API"], os.environ.get("ZABBIX_USER", "Admin"),
                                          os.environ.get("ZABBIX_PASSWORD", "zabbix"))
                return
            except Exception as e:
                log.info("aguardando Zabbix: %s", e)
                time.sleep(5)

    def setup_zabbix(self):
        z = self.z
        g = z.call("hostgroup.get", {"filter": {"name": [GROUP]}})
        self.groupid = g[0]["groupid"] if g else z.call("hostgroup.create", {"name": GROUP})["groupids"][0]
        tg = z.call("templategroup.get", {"filter": {"name": ["Templates/FWA"]}})
        tgid = tg[0]["groupid"] if tg else z.call("templategroup.create", {"name": "Templates/FWA"})["groupids"][0]
        nodata = max(30, int(round(INTERVAL * NODATA_FACTOR)))
        macros = [{"macro": "{$FWA.NODATA}", "value": f"{nodata}s"}, {"macro": "{$FWA.RSRP.MIN}", "value": str(RSRP_MIN)}]
        t = z.call("template.get", {"filter": {"host": [TEMPLATE]}})
        if t:
            self.templateid = t[0]["templateid"]
            z.call("template.update", {"templateid": self.templateid, "macros": macros})
        else:
            self.templateid = z.call("template.create", {"host": TEMPLATE, "groups": [{"groupid": tgid}],
                                                         "macros": macros})["templateids"][0]
        existing = {i["key_"] for i in z.call("item.get", {"templateids": self.templateid, "output": ["key_"]})}
        items = [("fwa.inform", "Informe recebido pelo ACS", 3)] + list(FIELDS.values())
        for key, name, vtype in items:
            if key not in existing:
                z.call("item.create", {"hostid": self.templateid, "name": name, "key_": key, "type": 2,
                                       "value_type": vtype, "history": "30d",
                                       "tags": [{"tag": "componente", "value": "fwa"}]})
        have = {t["description"] for t in z.call("trigger.get", {"templateids": self.templateid,
                                                                  "output": ["description"]})}
        for desc, expr, prio, rec in TRIGGERS:
            if desc in have:
                continue
            tr = {"description": desc, "expression": expr, "priority": prio, "manual_close": 1}
            if rec:
                tr.update({"recovery_mode": 1, "recovery_expression": rec})
            z.call("trigger.create", tr)
        # O host padrão "Zabbix server" não faz parte do protótipo; é desativado para não poluir os alarmes
        for h in z.call("host.get", {"filter": {"host": ["Zabbix server"], "status": 0}, "output": ["hostid"]}):
            z.call("host.update", {"hostid": h["hostid"], "status": 1})
        log.info("Zabbix: modelo '%s' pronto (sem informe após %d s; RSRP mínimo %d dBm)", TEMPLATE, nodata, RSRP_MIN)

    def ensure_host(self, serial: str) -> str:
        if serial in self.hosts:
            return self.hosts[serial]
        inv = self.inventory.get(serial, {})
        host = inv.get("id", serial)
        found = self.z.call("host.get", {"filter": {"host": [host]}, "output": ["hostid"]})
        if not found:
            name = f"{host} – {inv['team']}" if inv.get("team") else host
            tags = [{"tag": "serial", "value": serial}, {"tag": "local", "value": inv.get("location", "não cadastrado")},
                    {"tag": "equipe", "value": inv.get("team", "não cadastrada")}]
            self.z.call("host.create", {"host": host, "name": name, "groups": [{"groupid": self.groupid}],
                                        "templates": [{"templateid": self.templateid}], "tags": tags})
            self.log_event("host_created", serial, host=host)
            log.info("Zabbix: kit %s registrado (%s)", host, serial)
        self.hosts[serial] = host
        return host

    def log_event(self, kind: str, serial: str, **extra):
        self.events.write(json.dumps({"t": time.time(), "event": kind, "serial": serial, **extra}) + "\n")

    # ------------------------------------------------------------ laço principal
    def poll(self):
        projection = ",".join(["_lastInform", "_deviceId._SerialNumber", *FIELDS])
        devices = nbi_get("/devices/", query="{}", projection=projection)
        batch, sent = [], {}
        for d in devices:
            serial = d.get("_deviceId", {}).get("_SerialNumber")
            last = d.get("_lastInform")
            if not serial or not last or self.last_seen.get(serial) == last:
                continue
            if value(d, P + "RSRP") is None:  # ainda sem os parâmetros da provision
                continue
            host = self.ensure_host(serial)
            now = time.time()
            batch.append({"host": host, "key": "fwa.inform", "value": "1", "clock": int(now)})
            vals = {}
            for path, (key, _, _) in FIELDS.items():
                v = value(d, path)
                if v is not None:
                    batch.append({"host": host, "key": key, "value": str(v), "clock": int(now)})
                    vals[key] = v
            sent[serial] = (last, host, vals)
        if not batch:
            return
        info = zabbix.send(self.server, batch)
        if "failed: 0" not in info:
            # Host recém-criado ainda fora do cache de configuração do servidor Zabbix:
            # os valores serão reenviados no próximo ciclo.
            log.info("Zabbix sender: %s (reenvio no próximo ciclo)", info)
            self.hosts.clear()
            return
        for serial, (last, host, vals) in sent.items():
            self.last_seen[serial] = last
            self.log_event("inform_forwarded", serial, host=host, last_inform=iso_to_epoch(last), values=vals)

    def run(self):
        while True:
            try:
                self.setup_genieacs()
                break
            except Exception as e:
                log.info("aguardando GenieACS: %s", e)
                time.sleep(5)
        self.connect_zabbix()
        self.setup_zabbix()
        while True:
            t0 = time.time()
            try:
                self.poll()
            except Exception as e:
                log.warning("falha no ciclo de monitoramento: %s", e)
                if "Bearer" in str(e) or "re-login" in str(e).lower():
                    self.connect_zabbix()
            time.sleep(max(0.0, POLL - (time.time() - t0)))


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    Monitor().run()
