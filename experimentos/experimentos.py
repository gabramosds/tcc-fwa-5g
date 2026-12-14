"""Experimentos de avaliação do protótipo de central de monitoramento de kits FWA.

E1 - Tempo de detecção: para cada intervalo de informe TR-069, injeta nos kits
     simulados três tipos de evento (desligamento, sinal fraco e nova sessão PDU)
     em instantes aleatórios do ciclo de informe e mede o tempo até o alarme
     correspondente ser gerado no Zabbix.
E2 - Escala: cria N kits novos de uma vez e mede o tempo até o primeiro informe
     no ACS, o registro automático no Zabbix e o primeiro dado aceito; registra
     o uso de CPU e memória dos contêineres em regime.

Uso:
  python experimentos.py e1 --intervals 30 60 120 --rounds 5
  python experimentos.py e2 --sizes 10 50 100
Os resultados são gravados em ../resultados/ (CSV e JSON).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "resultados"
SIM = "http://127.0.0.1:8090"
NBI = "http://127.0.0.1:7557"
ZAPI = "http://127.0.0.1:8081/api_jsonrpc.php"
NODATA_FACTOR = 2.5
EVENTS = {  # tipo de evento -> trecho do nome do alarme no Zabbix
    "desligamento": "sem informe",
    "sinal_fraco": "sinal fraco",
    "nova_sessao_pdu": "nova sessão PDU",
}


class Zabbix:
    def __init__(self):
        self.tok = None
        self.tok = self.call("user.login", {"username": "Admin", "password": "zabbix"})

    def call(self, method, params):
        h = {"Content-Type": "application/json-rpc"}
        if self.tok:
            h["Authorization"] = f"Bearer {self.tok}"
        r = requests.post(ZAPI, headers=h, timeout=30,
                          data=json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})).json()
        if "error" in r:
            raise RuntimeError(r["error"])
        return r["result"]

    def hostid(self, host):
        h = self.call("host.get", {"filter": {"host": [host]}, "output": ["hostid"]})
        return h[0]["hostid"] if h else None

    def problem_events(self, hostid, since):
        return self.call("event.get", {"source": 0, "object": 0, "value": 1, "hostids": [hostid],
                                       "time_from": int(since) - 1, "output": ["clock", "ns", "name"]})


def sim(method, path, body=None):
    r = requests.request(method, SIM + path, json=body, timeout=60)
    r.raise_for_status()
    return r.json()


def set_interval(z: Zabbix, interval: int):
    """Altera o intervalo de informe no ACS (preset) e o limiar de 'sem informe' no Zabbix."""
    preset = requests.get(f"{NBI}/presets/", params={"query": json.dumps({"_id": "fwa"})}, timeout=30).json()[0]
    preset.pop("_id", None)
    preset["configurations"] = [{"type": "provision", "name": "fwa-inform", "args": [interval]}]
    requests.put(f"{NBI}/presets/fwa", json=preset, timeout=30).raise_for_status()
    tpl = z.call("template.get", {"filter": {"host": ["FWA Kit"]}, "output": ["templateid"]})[0]["templateid"]
    nodata = max(30, int(round(interval * NODATA_FACTOR)))
    z.call("template.update", {"templateid": tpl, "macros": [
        {"macro": "{$FWA.NODATA}", "value": f"{nodata}s"}, {"macro": "{$FWA.RSRP.MIN}", "value": "-110"}]})
    # Sessões espalhadas ao longo de um intervalo, para aplicar o novo valor sem
    # sincronizar os ciclos de informe dos kits
    kits = [k for k in sim("GET", "/kits") if k["powered"]]
    for i, k in enumerate(kits):
        time.sleep(interval / max(1, len(kits)))
        sim("POST", f"/kits/{k['serial']}/inform")
    return nodata


def monitor_log():
    p = OUT / "monitor.jsonl"
    with open(p, encoding="utf8") as f:
        return [json.loads(l) for l in f if l.strip()]


def docker_stats():
    out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], capture_output=True,
                         text=True, check=True).stdout
    rows = [json.loads(l) for l in out.splitlines() if l.strip()]
    return {r["Name"]: {"cpu": r["CPUPerc"], "mem": r["MemUsage"]} for r in rows if r["Name"].startswith("fwa-")}


# ---------------------------------------------------------------- E1
def e1(intervals, rounds, seed):
    rng = random.Random(seed)
    z = Zabbix()
    kits = [k for k in sim("GET", "/kits") if k["serial"].startswith("SIMFWA")][:9]
    hosts = {k["serial"]: k["id"] for k in kits}
    hostids = {s: z.hostid(h) for s, h in hosts.items()}
    OUT.mkdir(exist_ok=True)
    path = OUT / "e1_deteccao.csv"
    new = not path.exists()
    f = open(path, "a", newline="", encoding="utf8")
    w = csv.writer(f)
    if new:
        w.writerow(["intervalo_s", "limiar_sem_informe_s", "rodada", "kit", "evento", "t_evento", "t_alarme",
                    "latencia_s", "t_ultimo_informe_antes", "t_primeiro_informe_depois", "detectado"])
    for interval in intervals:
        nodata = set_interval(z, interval)
        print(f"== intervalo {interval} s (sem informe após {nodata} s): estabilizando {2 * interval} s", flush=True)
        time.sleep(2 * interval + 10)
        for r in range(rounds):
            order = [k["serial"] for k in kits]
            rng.shuffle(order)
            plan = {s: list(EVENTS)[i // 3] for i, s in enumerate(order)}  # 3 kits por tipo de evento
            delays = {s: rng.uniform(0, interval) for s in order}         # fase aleatória no ciclo de informe
            t0 = time.time()
            t_event = {}
            for s in sorted(order, key=delays.get):
                time.sleep(max(0.0, t0 + delays[s] - time.time()))
                ev = plan[s]
                if ev == "desligamento":
                    t_event[s] = sim("POST", f"/kits/{s}/power", {"on": False})["t"]
                elif ev == "sinal_fraco":
                    t_event[s] = sim("POST", f"/kits/{s}/signal", {"rsrp": -115})["t"]
                else:
                    t_event[s] = sim("POST", f"/kits/{s}/reattach")["t"]
            timeout = max(nodata + 90, 2 * interval + 60)
            found = {}
            while len(found) < len(order) and time.time() - t0 < interval + timeout:
                for s in order:
                    if s in found:
                        continue
                    for e in z.problem_events(hostids[s], t_event[s]):
                        clk = int(e["clock"]) + int(e["ns"]) / 1e9
                        if EVENTS[plan[s]] in e["name"] and clk >= int(t_event[s]):
                            found[s] = clk
                            break
                time.sleep(2)
            log = monitor_log()
            for s in order:
                ev = [x for x in log if x["serial"] == s and x["event"] == "inform_forwarded"]
                before = max((x["last_inform"] for x in ev if x["last_inform"] <= t_event[s]), default=None)
                after = min((x["last_inform"] for x in ev if x["last_inform"] > t_event[s]), default=None)
                ta = found.get(s)
                w.writerow([interval, nodata, r + 1, hosts[s], plan[s], f"{t_event[s]:.3f}",
                            f"{ta:.3f}" if ta else "", f"{ta - t_event[s]:.1f}" if ta else "",
                            f"{before:.3f}" if before else "", f"{after:.3f}" if after else "", int(bool(ta))])
            f.flush()
            lat = {e: [found[s] - t_event[s] for s in order if plan[s] == e and s in found] for e in EVENTS}
            print(f"  rodada {r + 1}: " + "; ".join(f"{e}: {[round(x) for x in v]}" for e, v in lat.items()), flush=True)
            # restauração: religa os kits desligados e remove a degradação de sinal
            for s in order:
                if plan[s] == "desligamento":
                    sim("POST", f"/kits/{s}/power", {"on": True})
                elif plan[s] == "sinal_fraco":
                    sim("POST", f"/kits/{s}/signal", {"rsrp": None})
            time.sleep(interval + 40)  # religamento (20 s) + informes de recuperação
    f.close()


# ---------------------------------------------------------------- E2
def e2(sizes, interval):
    z = Zabbix()
    set_interval(z, interval)
    OUT.mkdir(exist_ok=True)
    results = []
    for n in sizes:
        prefix = f"E2N{n}X"
        print(f"== criando {n} kits ({prefix})", flush=True)
        created = sim("POST", "/kits", {"count": n, "prefix": prefix, "rsrp": -80})
        t_create = {c["serial"]: c["created_at"] for c in created}
        deadline = time.time() + 300
        first_data = {}
        while time.time() < deadline and len(first_data) < n:
            for x in monitor_log():
                if x["serial"] in t_create and x["event"] == "inform_forwarded":
                    first_data.setdefault(x["serial"], x)
            time.sleep(3)
        log = monitor_log()
        host_created = {x["serial"]: x["t"] for x in log if x["serial"] in t_create and x["event"] == "host_created"}
        q = json.dumps({"_deviceId._SerialNumber": {"$regex": f"^{prefix}"}})
        devs = requests.get(f"{NBI}/devices/", params={"query": q, "projection": "_registered,_deviceId._SerialNumber"},
                            timeout=60).json()
        registered = {d["_deviceId"]["_SerialNumber"]: d["_registered"] for d in devs}
        from datetime import datetime
        rows = []
        for s, tc in t_create.items():
            reg = datetime.fromisoformat(registered[s].replace("Z", "+00:00")).timestamp() if s in registered else None
            fd = first_data.get(s)
            rows.append({"serial": s, "acs_registro_s": reg - tc if reg else None,
                         "zabbix_host_s": host_created[s] - tc if s in host_created else None,
                         "primeiro_dado_s": fd["t"] - tc if fd else None})
        time.sleep(2 * interval)  # regime: todos os kits informando periodicamente
        stats = docker_stats()
        total = len(sim("GET", "/kits"))
        results.append({"n_novos": n, "kits_total": total, "intervalo_s": interval, "kits": rows, "docker_stats": stats})
        ok = [r for r in rows if r["primeiro_dado_s"] is not None]
        print(f"  {len(ok)}/{n} com dados; primeiro dado: máx {max(r['primeiro_dado_s'] for r in ok):.1f} s", flush=True)
    with open(OUT / "e2_escala.json", "w", encoding="utf8") as f:
        json.dump(results, f, indent=1, ensure_ascii=False)


def cleanup(prefix_regex="^E2N"):
    """Remove do GenieACS e do Zabbix os kits criados no E2. Reinicie o simulador ANTES, senão os kits voltam a se registrar."""
    z = Zabbix()
    q = json.dumps({"_deviceId._SerialNumber": {"$regex": prefix_regex}})
    for d in requests.get(f"{NBI}/devices/", params={"query": q, "projection": "_id"}, timeout=60).json():
        requests.delete(f"{NBI}/devices/{quote(d['_id'], safe='')}", timeout=30)
    hosts = z.call("host.get", {"search": {"host": "E2N"}, "output": ["hostid"]})
    if hosts:
        z.call("host.delete", [h["hostid"] for h in hosts])
    print(f"removidos {len(hosts)} hosts do Zabbix")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("e1"); a.add_argument("--intervals", type=int, nargs="+", default=[30, 60, 120])
    a.add_argument("--rounds", type=int, default=5); a.add_argument("--seed", type=int, default=2026)
    b = sub.add_parser("e2"); b.add_argument("--sizes", type=int, nargs="+", default=[10, 50, 100])
    b.add_argument("--interval", type=int, default=60)
    sub.add_parser("cleanup")
    args = ap.parse_args()
    if args.cmd == "e1":
        e1(args.intervals, args.rounds, args.seed)
    elif args.cmd == "e2":
        e2(args.sizes, args.interval)
    else:
        cleanup()
