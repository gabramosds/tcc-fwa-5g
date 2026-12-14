# Central de monitoramento de kits FWA 5G (protótipo)

Protótipo desenvolvido no TCC "Uso de FWA 5G como apoio à comunicação em cenários de
desastres naturais" (FURB, 2026/2). Implementa, em ambiente local, a central de
gerenciamento proposta no artigo: um ACS TR-069 (GenieACS) recebe os informes dos kits,
um serviço de monitoramento leva os indicadores ao Zabbix, que gera os alarmes, e o
Grafana apresenta o painel ao centro de operações.

**Importante:** a validação usa kits **simulados**. O simulador segue o protocolo
CWMP (TR-069) e o modelo de dados padronizado TR-181 (Device:2.19); a CPE ZTE G5TS usada
no teste de campo não foi conectada ao protótipo, e o modelo de dados que ela expõe por
TR-069 não foi verificado.

## Componentes

| Componente | Origem | Função |
|---|---|---|
| `fwa_sim/` | desenvolvido | Simulador de kits FWA: clientes CWMP com modelo TR-181 (RSRP, RSRQ, RSSI, tecnologia, IPv4) e API de injeção de eventos |
| `fwa_monitor/` | desenvolvido | Configura o GenieACS (provision/preset) e o Zabbix (modelo, gatilhos), registra os kits automaticamente e encaminha os indicadores |
| `genieacs/provisions/fwa-inform.js` | desenvolvido | Provision TR-069: intervalo de informe, credenciais e atualização dos indicadores a cada sessão |
| `grafana/` | desenvolvido | Fonte de dados e painel "Central de monitoramento de kits FWA 5G" |
| `experimentos/` | desenvolvido | Experimentos E1 (tempo de detecção) e E2 (escala) |
| GenieACS 1.2.16, MongoDB 8.0 | terceiros | ACS TR-069 |
| Zabbix 7.0 LTS, PostgreSQL 17 | terceiros | Armazenamento de métricas e gatilhos de alarme |
| Grafana 12.4 + plugin Zabbix 6.10 | terceiros | Painel |

## Fluxo

1. Cada kit abre sessões TR-069 periódicas com o GenieACS (evento `2 PERIODIC`) e, ao
   ligar, informa `1 BOOT` (e `0 BOOTSTRAP` na primeira conexão).
2. A provision `fwa-inform` define o intervalo de informe e lê RSRP, RSRQ, RSSI,
   tecnologia de acesso, estado da interface e IPv4 em toda sessão.
3. O `fwa-monitor` consulta a API NBI do GenieACS a cada 5 s; a cada novo informe,
   registra o kit no Zabbix (se necessário) e envia os valores por Zabbix sender.
4. Gatilhos do modelo "FWA Kit": sem informe por 2,5 intervalos (`nodata`), SS-RSRP
   abaixo de −110 dBm, troca de IPv4 (nova sessão PDU), tecnologia diferente de NR e
   interface celular inativa.

## Execução

Requisitos: Docker com Compose. Todas as portas ficam em 127.0.0.1.

```bash
docker compose up -d --build
```

| Serviço | Endereço | Acesso |
|---|---|---|
| Grafana (painel) | http://127.0.0.1:3001/d/fwa-kits | anônimo (ou admin/admin) |
| Zabbix | http://127.0.0.1:8081 | Admin/zabbix |
| GenieACS UI | http://127.0.0.1:3000 | configurar no primeiro acesso |
| API do simulador | http://127.0.0.1:8090/kits | — |

Injeção manual de eventos:

```bash
curl -X POST -d '{"on": false}'   http://127.0.0.1:8090/kits/SIMFWA0001/power    # desliga o kit
curl -X POST -d '{"rsrp": -115}'  http://127.0.0.1:8090/kits/SIMFWA0002/signal   # degrada o sinal
curl -X POST                      http://127.0.0.1:8090/kits/SIMFWA0003/reattach # nova sessão PDU
```

## Testes e experimentos

```bash
python -m venv .venv && .venv/bin/pip install requests pytest aiohttp PyYAML
cd fwa_sim && ../.venv/bin/python -m pytest -q            # testes unitários do simulador
cd ../experimentos
../.venv/bin/python experimentos.py e1 --intervals 30 60 120 --rounds 5
../.venv/bin/python experimentos.py e2 --sizes 10 50 100
docker compose restart fwa-sim                             # pare os kits do E2 antes da limpeza
../.venv/bin/python experimentos.py cleanup               # remove os kits do E2 do ACS e do Zabbix
```

Resultados em `resultados/` (`e1_deteccao.csv`, `e2_escala.json`, `monitor.jsonl`).

## Resultados obtidos (22/11/2026, notebook AMD Ryzen 7 5800H, 16 GB)

**E1 – tempo entre o evento e o alarme** (`resultados/e1_deteccao.csv`, 5 rodadas × 9 kits por intervalo,
135 eventos, todos alarmados). Mediana (mínimo–máximo), em segundos:

| Intervalo de informe | Limiar sem informe | Kit desligado | Sinal fraco | Nova sessão PDU |
|---|---|---|---|---|
| 30 s | 75 s | 82 (51–103) | 14 (1–29) | 24 (2–31) |
| 60 s | 150 s | 129 (100–166) | 33 (5–62) | 18 (4–58) |
| 120 s | 300 s | 266 (202–316) | 58 (5–120) | 75 (15–120) |

Eventos de sinal e de sessão são alarmados no primeiro informe após o evento (até 4,7 s depois
dele, pelo ciclo de consulta de 5 s). Kit desligado: entre 1,5 e 2,5 intervalos após o evento,
mais 5 a 33 s (encaminhamento + reavaliação de `nodata()` a cada 30 s pelo Zabbix).

**E2 – registro de novos kits** (`resultados/e2_escala.json`, intervalo de 60 s): lotes de 10, 50 e
100 kits novos (170 kits ativos ao final), todos registrados. Registro no ACS ≤ 3,0 s; cadastro no
Zabbix ≤ 15 s; primeiro dado aceito em 11,7 / 16,5 / 23,0 s (limitado pela atualização do cache de
configuração do Zabbix, 10 s); memória somada dos contêineres ≈ 1,6 GB com 170 kits.

A rodada-piloto do E1 está em `resultados/descartados/` e não foi usada.

## Demonstração (defesa)

```bash
docker compose up -d                     # sobe tudo (após a primeira execução, funciona sem internet)
cd experimentos
../.venv/bin/python demo.py preparar     # intervalo de 30 s, kits normais, alarmes antigos fechados
../.venv/bin/python demo.py sinal KIT-05     # alarme "sinal fraco" em até ~35 s
../.venv/bin/python demo.py desligar KIT-08  # alarme "sem informe" em ~45-110 s
../.venv/bin/python demo.py sessao KIT-03    # alarme "nova sessão PDU" (fecha sozinho no informe seguinte)
../.venv/bin/python demo.py status           # kits e alarmes ativos no terminal
../.venv/bin/python demo.py restaurar        # volta tudo ao normal
```

Painel: http://127.0.0.1:3001/d/fwa-kits?orgId=1&refresh=10s&from=now-15m&to=now&theme=light
