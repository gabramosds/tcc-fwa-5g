// Provision "fwa-inform" (GenieACS): executada em toda sessão TR-069 de um kit FWA.
// args[0]: intervalo de informe periódico em segundos.
const now = Date.now();
const interval = args[0] || 60;

// Configuração de gerência: informe periódico e credenciais da requisição de conexão
declare("Device.ManagementServer.PeriodicInformEnable", {value: 1}, {value: true});
declare("Device.ManagementServer.PeriodicInformInterval", {value: 1}, {value: interval});
declare("Device.ManagementServer.ConnectionRequestUsername", {value: 1}, {value: "acs"});
declare("Device.ManagementServer.ConnectionRequestPassword", {value: 1}, {value: "acs-fwa"});

// Identificação (lida uma vez)
declare("Device.DeviceInfo.SoftwareVersion", {value: 1});
declare("Device.Cellular.Interface.1.NetworkInUse", {value: 1});

// Indicadores de rádio, estado e endereço: atualizados a cada sessão
declare("Device.Cellular.Interface.1.RSRP", {value: now});
declare("Device.Cellular.Interface.1.RSRQ", {value: now});
declare("Device.Cellular.Interface.1.RSSI", {value: now});
declare("Device.Cellular.Interface.1.Status", {value: now});
declare("Device.Cellular.Interface.1.CurrentAccessTechnology", {value: now});
declare("Device.IP.Interface.1.IPv4Address.1.IPAddress", {value: now});
declare("Device.DeviceInfo.UpTime", {value: now});
