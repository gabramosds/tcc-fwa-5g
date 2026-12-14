"""Roteiro de demonstração do protótipo (defesa do TCC).

Uso (a partir da pasta experimentos/):
  ../.venv/bin/python demo.py preparar          # intervalo de 30 s, todos os kits ligados e com sinal normal
  ../.venv/bin/python demo.py status            # tabela com os kits e os alarmes ativos no Zabbix
  ../.venv/bin/python demo.py sinal KIT-05      # SS-RSRP de -115 dBm (alarme "sinal fraco")
  ../.venv/bin/python demo.py sessao KIT-03     # nova sessão PDU (troca de IPv4)
  ../.venv/bin/python demo.py desligar KIT-08   # kit sem energia (alarme "sem informe" em ~75-105 s)
  ../.venv/bin/python demo.py restaurar         # liga todos os kits e normaliza o sinal
"""
import sys
import time

from experimentos import Zabbix, set_interval, sim

INTERVALO = 30


def kits():
    return {k["id"]: k for k in sim("GET", "/kits")}


def serial(kit_id):
    k = kits().get(kit_id.upper())
    if not k:
        sys.exit(f"kit {kit_id} não encontrado; use: {', '.join(sorted(kits()))}")
    return k["serial"]


def grupo(z):
    return [z.call("hostgroup.get", {"filter": {"name": ["Kits FWA"]}})[0]["groupid"]]


def fechar_alarmes():
    z = Zabbix()
    ids = [p["eventid"] for p in z.call("problem.get", {"output": ["eventid"], "groupids": grupo(z)})]
    if ids:
        z.call("event.acknowledge", {"eventids": ids, "action": 1, "message": "preparação da demonstração"})
    print(f"{len(ids)} alarme(s) antigo(s) fechado(s)")


def restaurar():
    for k in kits().values():
        if not k["powered"]:
            sim("POST", f"/kits/{k['serial']}/power", {"on": True})
        if k.get("override"):
            sim("POST", f"/kits/{k['serial']}/signal", {})
    print("kits ligados e com sinal normal")


def status():
    z = Zabbix()
    print(f"{'Kit':8} {'Ligado':7} {'SS-RSRP':>8}  IPv4")
    for kid, k in sorted(kits().items()):
        p = k.get("params", {})
        rsrp = k.get("rsrp", p.get("Device.Cellular.Interface.1.RSRP", ""))
        print(f"{kid:8} {'sim' if k['powered'] else 'NÃO':7} {str(rsrp):>8}  {k.get('ip', '')}")
    probs = z.call("problem.get", {"output": ["name", "clock", "severity"], "groupids": grupo(z),
                                   "sortfield": ["eventid"], "sortorder": "DESC", "recent": False})
    print(f"\nAlarmes ativos no Zabbix: {len(probs)}")
    for pr in probs:
        print(f"  {time.strftime('%H:%M:%S', time.localtime(int(pr['clock'])))}  {pr['name']}")


def evento(nome, kit_id):
    s = serial(kit_id)
    t = time.strftime("%H:%M:%S")
    if nome == "sinal":
        sim("POST", f"/kits/{s}/signal", {"rsrp": -115})
        print(f"{t} {kit_id}: SS-RSRP -115 dBm. Alarme esperado no próximo informe (até ~{INTERVALO + 5} s).")
    elif nome == "sessao":
        r = sim("POST", f"/kits/{s}/reattach")
        print(f"{t} {kit_id}: nova sessão PDU {r['old_ip']} -> {r['new_ip']}. Alarme no próximo informe (até ~{INTERVALO + 5} s).")
    elif nome == "desligar":
        sim("POST", f"/kits/{s}/power", {"on": False})
        print(f"{t} {kit_id}: desligado. Alarme 'sem informe' após 2,5 intervalos sem dados (~{int(1.5 * INTERVALO)}-{int(2.5 * INTERVALO) + 35} s).")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "preparar":
        restaurar()
        fechar_alarmes()
        print(f"aplicando intervalo de informe de {INTERVALO} s (leva ~{INTERVALO} s)...")
        print(f"limiar 'sem informe': {set_interval(Zabbix(), INTERVALO)} s")
    elif cmd == "status":
        status()
    elif cmd == "restaurar":
        restaurar()
    elif cmd in ("sinal", "sessao", "desligar") and len(sys.argv) == 3:
        evento(cmd, sys.argv[2])
    else:
        sys.exit(__doc__)
