"""Testes unitários do simulador (codificação CWMP e métodos RPC). Execução: pytest -q"""
import asyncio
import xml.etree.ElementTree as ET

import cwmp
from sim import Kit

DEFAULTS = {"manufacturer": "TCC-SIM", "oui": "000000", "product_class": "FWA-5G-SIM", "inform_interval": 60,
            "rsrp_jitter_db": 0, "access_technology": "NR", "network": "Unifique"}
CFG = {"id": "KIT-T", "serial": "SIMTEST01", "rsrp": -64, "rsrq": -11}


def make_kit():
    return Kit(CFG, DEFAULTS, "http://acs:7547/", "http://sim:8090")


def acs_request(method_xml: str) -> cwmp.Request:
    return cwmp.parse(cwmp.envelope("abc123", method_xml).encode())


def test_inform_bem_formado():
    k = make_kit()
    xml = cwmp.envelope("1", cwmp.inform(k.device_id, [("0 BOOTSTRAP", "")],
                                         [("Device.RootDataModelVersion", "2.19", "xsd:string")]))
    root = ET.fromstring(xml)
    assert root.find(".//{urn:dslforum-org:cwmp-1-0}Inform") is not None
    assert "SIMTEST01" in xml and "0 BOOTSTRAP" in xml


def test_parse_corpo_vazio():
    assert cwmp.parse(b"") is None
    assert cwmp.parse(b"   ") is None


def test_rssi_coerente_com_rsrp_e_rsrq():
    k = make_kit()
    p = k.params
    assert p["Device.Cellular.Interface.1.RSRP"][0] == -64
    assert p["Device.Cellular.Interface.1.RSRQ"][0] == -11
    # RSSI = RSRP - RSRQ + 10 log10(273) = -64 + 11 + 24,4 = -28,6 -> -29
    assert p["Device.Cellular.Interface.1.RSSI"][0] == -29


def test_get_parameter_values_caminho_parcial():
    k = make_kit()
    req = acs_request('<cwmp:GetParameterValues><ParameterNames soap-enc:arrayType="xsd:string[1]">'
                      "<string>Device.Cellular.Interface.1.</string></ParameterNames></cwmp:GetParameterValues>")
    body, _ = k._handle(req)
    assert "Device.Cellular.Interface.1.RSRP" in body and "Device.IP." not in body


def test_get_parameter_values_nome_invalido():
    k = make_kit()
    req = acs_request('<cwmp:GetParameterValues><ParameterNames soap-enc:arrayType="xsd:string[1]">'
                      "<string>Device.Inexistente</string></ParameterNames></cwmp:GetParameterValues>")
    body, _ = k._handle(req)
    assert "<FaultCode>9005</FaultCode>" in body


def test_get_parameter_names_proximo_nivel():
    k = make_kit()
    req = acs_request("<cwmp:GetParameterNames><ParameterPath>Device.</ParameterPath>"
                      "<NextLevel>true</NextLevel></cwmp:GetParameterNames>")
    body, _ = k._handle(req)
    for obj in ("Device.Cellular.", "Device.DeviceInfo.", "Device.IP.", "Device.ManagementServer."):
        assert f"<Name>{obj}</Name>" in body
    assert "Device.Cellular.Interface.1.RSRP" not in body


def test_set_parameter_values_altera_intervalo():
    k = make_kit()
    req = acs_request('<cwmp:SetParameterValues><ParameterList soap-enc:arrayType="cwmp:ParameterValueStruct[1]">'
                      "<ParameterValueStruct><Name>Device.ManagementServer.PeriodicInformInterval</Name>"
                      '<Value xsi:type="xsd:unsignedInt">30</Value></ParameterValueStruct></ParameterList>'
                      "<ParameterKey>k1</ParameterKey></cwmp:SetParameterValues>")
    body, _ = k._handle(req)
    assert "<Status>0</Status>" in body and k.interval == 30
    assert k.params["Device.ManagementServer.ParameterKey"][0] == "k1"


def test_set_parameter_values_somente_leitura():
    k = make_kit()
    req = acs_request('<cwmp:SetParameterValues><ParameterList soap-enc:arrayType="cwmp:ParameterValueStruct[1]">'
                      "<ParameterValueStruct><Name>Device.Cellular.Interface.1.RSRP</Name>"
                      '<Value xsi:type="xsd:int">-50</Value></ParameterValueStruct></ParameterList>'
                      "<ParameterKey></ParameterKey></cwmp:SetParameterValues>")
    body, _ = k._handle(req)
    assert "<FaultCode>9008</FaultCode>" in body


def test_metodo_nao_suportado():
    k = make_kit()
    body, _ = k._handle(acs_request("<cwmp:Download><CommandKey/></cwmp:Download>"))
    assert "<FaultCode>9000</FaultCode>" in body


def test_reattach_troca_ip_cgnat():
    k = make_kit()
    old = k.ip
    for _ in range(5):
        k.reattach()
        if k.ip != old:
            break
    assert k.ip != old and k.ip.startswith("100.")
    second = int(k.ip.split(".")[1])
    assert 64 <= second <= 127  # 100.64.0.0/10 (RFC 6598)


def test_sinal_degradado_e_restaurado():
    k = make_kit()
    k.override = {"rsrp": -115}
    k._update_dynamic()
    assert k.params["Device.Cellular.Interface.1.RSRP"][0] == -115
    k.override = {}
    k._update_dynamic()
    assert k.params["Device.Cellular.Interface.1.RSRP"][0] == -64


def test_kit_desligado_recusa_requisicao_de_conexao():
    async def run():
        k = make_kit()
        assert k.connection_request() is True
        await k.power(False)
        assert k.connection_request() is False
    asyncio.run(run())
