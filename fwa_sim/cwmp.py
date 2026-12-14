"""Codificação e decodificação de mensagens CWMP (TR-069) usadas pelo simulador.

Implementa apenas o subconjunto necessário para um CPE se comunicar com o
GenieACS: Inform, GetRPCMethods, GetParameterNames, GetParameterValues,
SetParameterValues, GetParameterAttributes, SetParameterAttributes, Reboot e
FactoryReset. Métodos não suportados recebem uma falha CWMP 9000.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

NS = {
    "soap-env": "http://schemas.xmlsoap.org/soap/envelope/",
    "soap-enc": "http://schemas.xmlsoap.org/soap/encoding/",
    "xsd": "http://www.w3.org/2001/XMLSchema",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "cwmp": "urn:dslforum-org:cwmp-1-0",
}
_NS_ATTRS = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items())

RPC_METHODS = [
    "GetRPCMethods", "GetParameterNames", "GetParameterValues", "SetParameterValues",
    "GetParameterAttributes", "SetParameterAttributes", "Reboot", "FactoryReset",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def envelope(req_id: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<soap-env:Envelope {_NS_ATTRS}>"
        f'<soap-env:Header><cwmp:ID soap-env:mustUnderstand="1">{escape(req_id)}</cwmp:ID></soap-env:Header>'
        f"<soap-env:Body>{body}</soap-env:Body></soap-env:Envelope>"
    )


def _fmt(value, xsd_type: str) -> str:
    if xsd_type == "xsd:boolean":
        return "true" if value else "false"
    return escape(str(value))


def param_list(items: list[tuple[str, object, str]]) -> str:
    inner = "".join(
        f"<ParameterValueStruct><Name>{escape(n)}</Name>"
        f'<Value xsi:type="{t}">{_fmt(v, t)}</Value></ParameterValueStruct>'
        for n, v, t in items
    )
    return f'<ParameterList soap-enc:arrayType="cwmp:ParameterValueStruct[{len(items)}]">{inner}</ParameterList>'


def inform(device_id: dict, events: list[tuple[str, str]], params: list[tuple[str, object, str]],
           retry: int = 0) -> str:
    ev = "".join(
        f"<EventStruct><EventCode>{escape(c)}</EventCode><CommandKey>{escape(k)}</CommandKey></EventStruct>"
        for c, k in events
    )
    return (
        "<cwmp:Inform><DeviceId>"
        f"<Manufacturer>{escape(device_id['manufacturer'])}</Manufacturer>"
        f"<OUI>{escape(device_id['oui'])}</OUI>"
        f"<ProductClass>{escape(device_id['product_class'])}</ProductClass>"
        f"<SerialNumber>{escape(device_id['serial'])}</SerialNumber>"
        f'</DeviceId><Event soap-enc:arrayType="cwmp:EventStruct[{len(events)}]">{ev}</Event>'
        f"<MaxEnvelopes>1</MaxEnvelopes><CurrentTime>{now_iso()}</CurrentTime>"
        f"<RetryCount>{retry}</RetryCount>{param_list(params)}</cwmp:Inform>"
    )


def fault(code: int, message: str) -> str:
    return (
        "<soap-env:Fault><faultcode>Client</faultcode><faultstring>CWMP fault</faultstring>"
        f"<detail><cwmp:Fault><FaultCode>{code}</FaultCode>"
        f"<FaultString>{escape(message)}</FaultString></cwmp:Fault></detail></soap-env:Fault>"
    )


class Request:
    """Requisição recebida do ACS (método, ID e elemento XML do corpo)."""

    def __init__(self, req_id: str, method: str, element: ET.Element):
        self.id, self.method, self.el = req_id, method, element

    def texts(self, tag: str) -> list[str]:
        return [e.text or "" for e in self.el.iter() if _local(e.tag) == tag]

    def first(self, tag: str, default: str = "") -> str:
        t = self.texts(tag)
        return t[0] if t else default


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse(xml_bytes: bytes) -> Request | None:
    """Decodifica a mensagem do ACS. Retorna None para corpo vazio."""
    if not xml_bytes or not xml_bytes.strip():
        return None
    root = ET.fromstring(xml_bytes)
    req_id, body = "", None
    for child in root:
        name = _local(child.tag)
        if name == "Header":
            for h in child:
                if _local(h.tag) == "ID":
                    req_id = h.text or ""
        elif name == "Body":
            body = child
    if body is None or len(body) == 0:
        return None
    el = body[0]
    return Request(req_id, _local(el.tag), el)
