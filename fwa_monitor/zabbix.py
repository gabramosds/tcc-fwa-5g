"""Cliente mínimo da API JSON-RPC do Zabbix 7.0 e do protocolo Zabbix sender."""
from __future__ import annotations

import json
import socket
import struct

import requests


class ZabbixAPI:
    def __init__(self, url: str, user: str, password: str):
        self.url, self.token, self._id = url, None, 0
        self.token = self.call("user.login", {"username": user, "password": password}, auth=False)

    def call(self, method: str, params, auth: bool = True):
        self._id += 1
        headers = {"Content-Type": "application/json-rpc"}
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        r = requests.post(self.url, headers=headers, timeout=30,
                          data=json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": self._id}))
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(f"{method}: {body['error']}")
        return body["result"]


def send(server: str, items: list[dict], port: int = 10051) -> str:
    """Envia valores a itens do tipo trapper (protocolo Zabbix sender)."""
    payload = json.dumps({"request": "sender data", "data": items}).encode()
    packet = b"ZBXD\x01" + struct.pack("<Q", len(payload)) + payload
    with socket.create_connection((server, port), timeout=10) as s:
        s.sendall(packet)
        header = _recv(s, 13)
        length = struct.unpack("<Q", header[5:13])[0]
        resp = json.loads(_recv(s, length))
    return resp.get("info", "")


def _recv(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("conexão encerrada pelo Zabbix")
        buf += chunk
    return buf
