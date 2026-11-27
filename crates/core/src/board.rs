//! Physical board descriptions and the checked QEMU assembly plan.
//! Front-end metadata is derived; it is never a second source of wiring.
use anyhow::{Context, Result, bail, ensure};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

mod models;
pub use models::{ModelQuery, query_models, wiring};

/// The original Mini ID remains reserved for existing instances and callers.
pub(crate) fn canonical_id(id: &str) -> &str {
    match id {
        "arcs-mini" => "arcs-mini2",
        _ => id,
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Board {
    pub schema_version: u32,
    pub id: String,
    pub name: String,
    pub chip: String,
    #[serde(default)]
    pub storage: Storage,
    #[serde(default, skip_serializing_if = "Memory::is_default")]
    pub memory: Memory,
    #[schemars(length(max = 64))]
    pub devices: BTreeMap<String, Device>,
    #[schemars(length(max = 128))]
    pub nets: BTreeMap<String, Net>,
    #[serde(default)]
    #[schemars(length(max = 32))]
    pub links: Vec<Link>,
    #[serde(default)]
    #[schemars(length(max = 64))]
    pub inputs: BTreeMap<String, Stimulus>,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Storage {
    #[serde(default, skip_serializing_if = "is_zero")]
    pub flash_bytes: u64,
}

/// Physical memory geometry; zero retains the chip's default configuration.
#[derive(Clone, Debug, Default, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Memory {
    #[serde(default, skip_serializing_if = "is_zero")]
    pub psram_bytes: u64,
}

impl Memory {
    fn is_default(&self) -> bool { self.psram_bytes == 0 }
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Device {
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(default = "empty_object")]
    pub parameters: Value,
}

fn is_zero(value: &u64) -> bool { *value == 0 }

fn empty_object() -> Value {
    json!({})
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Net {
    #[schemars(length(min = 1, max = 16))]
    pub endpoints: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pull: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Link {
    pub from: String,
    pub to: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Stimulus {
    Illuminance {
        device: String,
        #[serde(default)]
        description: Option<String>,
        unit: String,
        range: Range,
        default: u32,
    },
    Digital {
        net: String,
        #[serde(default)]
        description: Option<String>,
        default: bool,
    },
    Voltage {
        net: String,
        #[serde(default)]
        description: Option<String>,
        unit: String,
        range: Range,
        default: u32,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Range {
    pub min: u32,
    pub max: u32,
}

fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
}

pub fn pad(value: &str, chip: &str) -> Result<u8> {
    let name = value
        .strip_prefix("chip.P")
        .context("Expected a chip pad endpoint")?;
    let bank = match name.as_bytes().first() {
        Some(b'A') => 0,
        Some(b'B') => 32,
        _ => bail!("Unknown pad bank: {value}"),
    };
    let number: u8 = name[1..].parse().context("Invalid pad number")?;
    ensure!(
        number
            < match (chip, bank) {
                ("venusa", 0) => 32,
                ("venusa", _) => 22,
                (_, 0) => 28,
                _ => 10,
            },
        "Chip pad does not exist: {value}"
    );
    ensure!(
        value == format!("chip.P{}{}", if bank == 0 { 'A' } else { 'B' }, number),
        "Pad names must use their canonical spelling: {value}"
    );
    Ok(bank + number)
}

const SUPPORTED_CHIPS: [&str; 3] = ["ls2663", "ls2684", "venusa"];
const UART2_MODULE_ROUTES: &[(u8, u8)] = &[(8, 9), (39, 38)];
const EXTIO_ADC_PINS: [u8; 8] = [66, 65, 84, 90, 91, 93, 94, 92];
const NOR_BYTES: u64 = 16 * 1024 * 1024;
const VENUSA_DVP_ROUTES: &[(&str, &[u8])] = &[
    ("MCLK", &[17, 20, 35]), ("PCLK", &[10, 13, 16, 23, 34]),
    ("HSYNC", &[8, 11, 14, 21, 32]), ("VSYNC", &[9, 12, 15, 22, 33]),
    ("D0", &[3, 18, 24]), ("D1", &[2, 25, 36]),
    ("D2", &[1, 26, 37]), ("D3", &[0, 27]),
    ("D4", &[28]), ("D5", &[29]), ("D6", &[30]), ("D7", &[31]),
];

const I2C_ROUTES: &[(&str, u8, u8, u8)] = &[
    ("ls2663", 39, 38, 0),
    ("ls2663", 23, 22, 0),
    ("ls2663", 20, 21, 0),
    ("ls2663", 33, 32, 1),
    ("ls2684", 39, 38, 0),
    ("ls2684", 23, 22, 0),
    ("ls2684", 20, 21, 0),
    ("ls2684", 33, 32, 1),
    ("ls2684", 19, 18, 1),
];

fn i2c_routes() -> Vec<(&'static str, u8, u8, u8)> {
    let masks: [(u64, u64); 2] = [
        (0xa96a3895555u64 | 0x500000000000, 0x15695c76aaaa | 0xa00000000000),
        (0xa00000000000 | 0x52d4712aaaa, 0x400000000000 | 0xad2b8ed5555),
    ];
    let mut routes = I2C_ROUTES.to_vec();
    for scl in 0..54 {
        for sda in 0..54 {
            if scl == sda { continue; }
            let buses: Vec<_> = masks.iter().enumerate().filter(|(_, (clock, data))|
                clock & (1 << scl) != 0 && data & (1 << sda) != 0).collect();
            if buses.len() == 1 { routes.push(("venusa", scl, sda, buses[0].0 as u8)); }
        }
    }
    routes
}

fn spi_routes(chip: &str) -> &'static [(u64, u64)] {
    if chip == "venusa" {
        &[(0x50208410408, 0x81002082040), (0x44828420804, 0xa0200808020)]
    } else {
        &[
            (0x28202208208, 0x14101104104),
            (0x802020820 | (1 << 17), 0x28201208208 | (1 << 15)),
            (0x14102104104, 0x2004082082),
        ]
    }
}

// ARCS PinMux function 30: clock, IO0, IO1, IO2, IO3.
// These are chip signal routes; boards choose one pad for each endpoint.
fn qspi_routes(chip: &str) -> &'static [u64] {
    if chip == "venusa" { &[] } else {
        &[0x800420810, 0x8200808088, 0x4101104044, 0x1002041201, 0x404010100]
    }
}

fn sd_pads(chip: &str) -> [u8; 6] {
    if chip == "venusa" {
        [42, 43, 44, 45, 46, 47]
    } else {
        [6, 7, 5, 4, 9, 8]
    }
}

const ROTATIONS: [u32; 4] = [0, 90, 180, 270];
const EXTIO_ADDRESSES: [u8; 2] = [0x6c, 0x15];
const TYPEC_ADDRESSES: [u8; 2] = [0x31, 0x21];

const EXTIO: &str = "listenai-extio-ch32v003-v1.3";
const GXA574: &str = "gxa574";

fn expander_model(model: &str) -> bool {
    model == EXTIO || model == GXA574
}

fn extio_pin(port: &str) -> Option<u8> {
    let text = port.strip_prefix('P')?;
    let bank = match text.as_bytes().first()? {
        b'A' => 0,
        b'C' => 2,
        b'D' => 3,
        _ => return None,
    };
    let bit: u8 = text[1..].parse().ok()?;
    let masks = [6u8, 0, 0x9f, 0x7f];
    if bit >= 8 || masks[bank] & (1 << bit) == 0 {
        return None;
    }
    (port == format!("P{}{}", char::from(b'A' + bank as u8), bit))
        .then_some(64 + bank as u8 * 8 + bit)
}

fn gxa574_pin(port: &str) -> Option<u8> {
    port.strip_prefix('P')?
        .parse::<u8>()
        .ok()
        .filter(|pin| *pin < 8)
        .map(|pin| 64 + pin)
}

fn expander_pin(model: &str, port: &str) -> Option<u8> {
    match model {
        EXTIO => extio_pin(port),
        GXA574 => gxa574_pin(port),
        _ => None,
    }
}

fn expander_address(model: &str, parameters: &Value) -> Result<u8> {
    let address = if model == GXA574 {
        serde_json::from_value::<Gxa574>(parameters.clone())?.address
    } else {
        serde_json::from_value::<Extio>(parameters.clone())?.address
    };
    ensure!(
        if model == GXA574 {
            address == 0x20
        } else {
            EXTIO_ADDRESSES.contains(&address)
        },
        "Unsupported GPIO expander address"
    );
    Ok(address)
}

fn ports(model: &str) -> Result<&'static [&'static str]> {
    Ok(models::find(model)?.ports)
}

impl Board {
    fn flash_devices(&self) -> Result<Vec<crate::storage::FlashDevice>> {
        use crate::storage::FlashDevice;
        let mut devices = Vec::new();
        for (id, device) in &self.devices {
            if device.model != "spi-nor" { continue; }
            let p: SerialNor = serde_json::from_value(device.parameters.clone())?;
            ensure!(p.capacity_bytes.is_power_of_two()
                && (65536..=16777216).contains(&p.capacity_bytes),
                "NOR capacity must be a power of two from 64 KiB through 16 MiB");
            ensure!(p.chip_select <= 1 && (self.chip != "venusa" || p.chip_select == 0),
                "Unsupported NOR chip select");
            let bus = self.linked(&format!("{id}.bus"))?;
            ensure!(bus == "chip.flash.data",
                "NOR requires a serial memory controller link");
            if p.chip_select == 1 {
                ensure!(matches!(self.chip_pad(&format!("{id}.CS"))?, 10 | 11), "Unsupported SPIB CS1 pad route");
            } else {
                ensure!(!self.nets.values().any(|n| n.endpoints.contains(&format!("{id}.CS"))),
                    "Primary NOR uses the controller's dedicated chip select");
            }
            devices.push(FlashDevice::new(id, p.chip_select, p.capacity_bytes));
        }
        if devices.is_empty() {
            ensure!(self.storage.flash_bytes == NOR_BYTES,
                "Board must declare its NOR devices");
            devices.push(FlashDevice::new("flash0", 0, NOR_BYTES as usize));
        }
        devices.sort_by_key(|v| v.chip_select);
        ensure!(devices.len() <= 2 && devices.iter().enumerate().all(|(i,v)| v.chip_select as usize == i),
            "NOR chip selects must be unique and start at CS0");
        Ok(devices)
    }

    fn net(&self, endpoint: &str) -> Option<(&str, &Net)> {
        self.nets
            .iter()
            .find(|(_, n)| n.endpoints.iter().any(|e| e == endpoint))
            .map(|(name, net)| (name.as_str(), net))
    }

    fn chip_pad(&self, endpoint: &str) -> Result<u8> {
        let (_, net) = self
            .net(endpoint)
            .with_context(|| format!("Unconnected endpoint: {endpoint}"))?;
        let mut pads = Vec::new();
        for endpoint in &net.endpoints {
            if endpoint.starts_with("chip.") {
                pads.push(pad(endpoint, &self.chip)?);
            } else if let Some((id, port)) = endpoint.split_once('.') {
                if let Some(device) = self.devices.get(id) {
                    let pin = expander_pin(&device.model, port);
                    if let Some(pin) = pin {
                        pads.push(pin);
                    }
                }
            }
        }
        ensure!(
            pads.len() == 1,
            "Endpoint requires exactly one chip or expander pin: {endpoint}"
        );
        Ok(pads[0])
    }

    fn single(&self, model: &str) -> Result<Option<(&str, &Device)>> {
        let matches = self
            .devices
            .iter()
            .filter(|(_, d)| d.model == model)
            .collect::<Vec<_>>();
        ensure!(matches.len() <= 1, "At most one {model} is supported");
        Ok(matches.first().map(|(id, dev)| (id.as_str(), *dev)))
    }

    fn expander(&self) -> Result<Option<(&str, &Device)>> {
        let mut matches = self.devices.iter().filter(|(_, d)| expander_model(&d.model));
        let first = matches.next();
        ensure!(matches.next().is_none(), "At most one GPIO expander is supported");
        Ok(first.map(|(id, d)| (id.as_str(), d)))
    }

    fn linked(&self, endpoint: &str) -> Result<String> {
        let matches = self
            .links
            .iter()
            .filter(|l| l.to == endpoint)
            .collect::<Vec<_>>();
        ensure!(matches.len() == 1, "Expected one source for {endpoint}");
        Ok(matches[0].from.clone())
    }

    pub fn compile(&self) -> Result<Value> {
        ensure!(self.schema_version == 1, "Unsupported board schema version");
        ensure!(
            identifier(&self.id)
                && (1..=80).contains(&self.name.chars().count())
                && !self.name.chars().any(char::is_control),
            "Invalid board ID or name"
        );
        ensure!(
            SUPPORTED_CHIPS.contains(&self.chip.as_str()),
            "Board assembly is unavailable for chip {}",
            self.chip
        );
        self.expander()?;
        ensure!(
            self.memory.psram_bytes == 0
                || (self.chip == "venusa"
                    && [8 * 1024 * 1024, 16 * 1024 * 1024].contains(&self.memory.psram_bytes)),
            "Unsupported PSRAM geometry for chip {}", self.chip
        );
        let flash_devices = self.flash_devices()?;
        let flash_bytes: u64 = flash_devices.iter().map(|v| v.capacity_bytes as u64).sum();
        ensure!(self.storage.flash_bytes == 0 || self.storage.flash_bytes == flash_bytes,
                "Storage size must match the declared NOR devices");
        ensure!(
            self.devices.len() <= 64 && self.nets.len() <= 128 && self.links.len() <= 32,
            "Board description exceeds assembly limits"
        );
        for (id, device) in &self.devices {
            ensure!(identifier(id) && id != "chip", "Invalid device ID: {id}");
            ports(&device.model)?;
            ensure!(
                device.parameters.is_object(),
                "Device parameters must be an object: {id}"
            );
        }
        let mut endpoints = BTreeSet::new();
        for (name, net) in &self.nets {
            ensure!(
                identifier(name) && !net.endpoints.is_empty() && net.endpoints.len() <= 16,
                "Invalid net: {name}"
            );
            ensure!(
                matches!(net.pull.as_deref(), None | Some("up" | "down")),
                "Invalid net pull: {name}"
            );
            for endpoint in &net.endpoints {
                ensure!(
                    endpoints.insert(endpoint),
                    "Endpoint belongs to multiple nets: {endpoint}"
                );
                if endpoint == "chip.SD_CD" || (endpoint == "chip.RESET_N" && self.chip != "venusa") {
                } else if endpoint.starts_with("chip.") {
                    pad(endpoint, &self.chip)?;
                } else {
                    let (id, port) = endpoint.split_once('.').context("Malformed endpoint")?;
                    let device = self
                        .devices
                        .get(id)
                        .with_context(|| format!("Unknown device: {id}"))?;
                    ensure!(
                        ports(&device.model)?.contains(&port),
                        "Unknown port: {endpoint}"
                    );
                }
            }
        }
        for (name, net) in &self.nets {
            let mut drivers = 0;
            let mut analog = false;
            let mut digital = false;
            for endpoint in &net.endpoints {
                let (id, port) = endpoint.split_once('.').context("Malformed endpoint")?;
                if id == "chip" {
                    continue;
                }
                let model = self.devices[id].model.as_str();
                let is_analog = models::analog(model);
                analog |= is_analog;
                digital |= !is_analog && model != EXTIO;
                drivers += usize::from(models::fixed_output(model, port));
            }
            ensure!(drivers <= 1, "Multiple fixed drivers on net {name}");
            ensure!(
                !(analog && digital),
                "Mixed analog and digital ports on net {name}"
            );
        }
        if let Some((_, net)) = self.net("chip.RESET_N") {
            ensure!(net.endpoints.len() == 2 && net.endpoints.iter().any(|e| {
                e.split_once('.').is_some_and(|(id, port)| port == "RESET_N"
                    && self.devices.get(id).is_some_and(|d| d.model == "hold-reset"))
            }), "RESET_N requires one hold-reset output");
        }
        for (name, net) in &self.nets {
            let pins = net
                .endpoints
                .iter()
                .filter(|endpoint| {
                    endpoint.starts_with("chip.P")
                        || endpoint.split_once('.').is_some_and(|(id, port)| {
                            self.devices.get(id).is_some_and(|d| expander_pin(&d.model, port).is_some())
                        })
                })
                .count();
            ensure!(pins <= 1, "Direct GPIO-to-GPIO net is unavailable: {name}");
        }
        let mut link_targets = BTreeSet::new();
        for link in &self.links {
            ensure!(
                link_targets.insert(&link.to),
                "Multiple sources for {}",
                link.to
            );
            let (source, signal) = link.from.split_once('.').context("Invalid link source")?;
            let (target, input) = link.to.split_once('.').context("Invalid link target")?;
            let target = self.devices.get(target).context("Unknown link target")?;
            if source == "chip" {
                ensure!(
                    (signal == "flash.data" && target.model == "spi-nor" && input == "bus")
                        || (self.chip != "venusa"
                        && ((signal == "usb0.host"
                            && target.model == "husb320-ba"
                            && input == "partner")
                            || (signal == "codec.dac"
                                 && matches!(target.model.as_str(), "fs1815cn-v1" | "aw8737a")
                                && input == "analog"))),
                    "Unsupported chip resource link"
                );
                continue;
            }
            let source = self.devices.get(source).context("Unknown link source")?;
            ensure!(
                target.model == "display-panel"
                    && matches!(
                        (source.model.as_str(), signal, input),
                        ("st7789" | "sc919" | "axs15231e" | "jd79651c", "pixels", "pixels") | ("backlight", "brightness", "brightness")
                    ),
                "Incompatible device link: {} -> {}",
                link.from,
                link.to
            );
        }
        let mut buses: BTreeMap<u8, (u8, u8, BTreeSet<u8>)> = BTreeMap::new();
        for (id, device) in &self.devices {
            let address = match device.model.as_str() {
                "ls8500" => 0x54,
                "gc0328" => 0x21,
                "bf3901" => 0x6e,
                "cst328" => 0x1d,
                "cst836u" => serde_json::from_value::<Cst836u>(device.parameters.clone())?.address,
                "fs1815cn-v1" => 0x34,
                "sc919-touch-v1" => 0x28,
                "axs15231e-touch-ve4" => 0x3b,
                EXTIO | GXA574 => expander_address(&device.model, &device.parameters)?,
                "husb320-ba" => serde_json::from_value::<TypeC>(device.parameters.clone())?.address,
                _ => continue,
            };
            let scl = self.chip_pad(&format!("{id}.SCL"))?;
            let sda = self.chip_pad(&format!("{id}.SDA"))?;
            let bus = i2c_routes()
                .iter()
                .find(|(chip, clock, data, _)| *chip == self.chip && *clock == scl && *data == sda)
                .map(|(_, _, _, bus)| *bus)
                .with_context(|| format!("Unsupported I2C pad route for {id}"))?;
            let route = buses
                .entry(bus)
                .or_insert_with(|| (scl, sda, BTreeSet::new()));
            ensure!(
                route.0 == scl && route.1 == sda,
                "Shared I2C devices must share physical nets"
            );
            ensure!(
                route.2.insert(address),
                "Duplicate I2C slave address on controller {bus}"
            );
        }
        let mut compiled = json!({"id":self.id,"name":self.name,"chip":self.chip,
            "flash_bytes":flash_bytes,"flash_devices":flash_devices,"uart_channels":[0,1,2],"audio":self.single("audio-amplifier")?.is_some() || self.single("fs1815cn-v1")?.is_some() || self.single("aw8737a")?.is_some(),
            "buttons":[],"rotaries":[],"indicators":[],"inputs":[],"definition":self,
            "runtime":{"machine":"arcs-board","capabilities":{"snapshot":true,"wifi":true,
                "sd":false,"usb_adb":true,"usb_cdc":true,"download":true,"signals":true,"signal_trace":true,"events":true,
                "button_sequence":true}},
                "assembly":{"version":1,"chip":self.chip,"buttons":[],"rotaries":[],"indicators":[]}});
        if self.chip == "venusa" {
            compiled["runtime"] = json!({"available":true,"machine":"venusa-board",
                "capabilities":{"snapshot":true,"wifi":false,"sd":false,"usb_adb":false,"usb_cdc":true,
                    "download":false,"signals":true,"signal_trace":true,"events":false,"button_sequence":false,"audio":false}});
        }
        let assembly = self.assemble(&mut compiled)?;
        if assembly.get("modem").is_some() {
            compiled["uart_channels"] = json!([0, 1]);
        }
        compiled["assembly"] = assembly;
        crate::signals::definitions(&compiled)?;
        Ok(compiled)
    }

    fn assemble(&self, compiled: &mut Value) -> Result<Value> {
        ensure!(
            self.devices
                .values()
                .filter(|d| matches!(d.model.as_str(), "cst328" | "sc919-touch-v1" | "axs15231e-touch-ve4" | "cst836u"))
                .count()
                <= 1,
            "At most one touch controller is supported"
        );
        let mut plan = compiled["assembly"].clone();
        for (id, device) in &self.devices {
            if device.model == "spi-nor" {
                let p: SerialNor = serde_json::from_value(device.parameters.clone())?;
                if p.chip_select == 1 {
                    plan["nor_cs1"] = json!({"CS":self.chip_pad(&format!("{id}.CS"))?});
                }
            }
        }
        if self.chip == "venusa" {
            plan["psram_bytes"] = json!(if self.memory.psram_bytes == 0 {
                8 * 1024 * 1024
            } else { self.memory.psram_bytes });
        }
        plan["nor"] = json!(self.flash_devices()?.iter().map(|v| json!({
            "id":v.id,"chip_select":v.chip_select,"capacity_bytes":v.capacity_bytes
        })).collect::<Vec<_>>());
        if let Some((id, dev)) = self.expander()? {
            let address = expander_address(&dev.model, &dev.parameters)?;
            plan["extio"] = json!({"id":id,"SCL":self.chip_pad(&format!("{id}.SCL"))?,
                "SDA":self.chip_pad(&format!("{id}.SDA"))?,"address":address,"model":dev.model});
        }
        if let Some((id, dev)) = self.single("husb320-ba")? {
            let p: TypeC = serde_json::from_value(dev.parameters.clone())?;
            ensure!(
                TYPEC_ADDRESSES.contains(&p.address),
                "Invalid HUSB320 address strap"
            );
            let mut device = json!({"SCL":self.chip_pad(&format!("{id}.SCL"))?,
                "SDA":self.chip_pad(&format!("{id}.SDA"))?,"address":p.address,
                "usb_host":self.links.iter().any(|l| l.to == format!("{id}.partner"))});
            for port in ["INT_N", "ID"] {
                if self.net(&format!("{id}.{port}")).is_some() {
                    device[port] = json!(self.chip_pad(&format!("{id}.{port}"))?);
                }
            }
            plan["typec"] = device;
        }
        let mut pulls = Vec::new();
        for net in self.nets.values() {
            if let Some(pull) = &net.pull {
                for endpoint in &net.endpoints {
                    let is_pin = endpoint.starts_with("chip.P")
                        || endpoint.split_once('.').is_some_and(|(id, port)| {
                            self.devices.get(id).is_some_and(|d| expander_pin(&d.model, port).is_some())
                        });
                    if is_pin {
                        pulls.push(json!({"pad":self.chip_pad(endpoint)?,"level":pull=="up"}));
                    }
                }
            }
        }
        plan["pulls"] = json!(pulls);
        if let Some((screen_id, screen)) = self.single("display-panel")? {
            let lcd = self.single("st7789")?;
            let epd = self.single("jd79651c")?;
            let qspi = self.single("sc919")?;
            let axs = self.single("axs15231e")?;
            ensure!(
                usize::from(lcd.is_some()) + usize::from(epd.is_some()) + usize::from(qspi.is_some()) + usize::from(axs.is_some()) == 1,
                "Display panel requires exactly one controller"
            );
            let (lcd_id, lcd) = lcd.or(epd).or(qspi).or(axs).unwrap();
            let quad = matches!(lcd.model.as_str(), "sc919" | "axs15231e");
            ensure!(!quad || self.chip != "venusa", "QSPI panel route is unavailable on this chip");
            let epaper = lcd.model == "jd79651c";
            ensure!(
                self.linked(&format!("{screen_id}.pixels"))? == format!("{lcd_id}.pixels"),
                "Display panel pixel source does not match its controller"
            );
            let light = self.single("backlight")?;
            if epaper {
                ensure!(
                    light.is_none()
                        && !self
                            .links
                            .iter()
                            .any(|link| link.to == format!("{screen_id}.brightness")),
                    "Electronic paper cannot have a backlight or brightness link"
                );
            } else {
                let (bl_id, _) = light.context("Display panel requires a backlight")?;
                ensure!(
                    self.linked(&format!("{screen_id}.brightness"))? == format!("{bl_id}.brightness"),
                    "Display panel brightness source does not match its backlight"
                );
            }
            let (ram_width, ram_height) = if epaper { (176, 296) } else if lcd.model == "axs15231e" { (180, 720) } else { (240, 320) };
            let p: Panel = serde_json::from_value(screen.parameters.clone())?;
            ensure!(
                p.viewport.width > 0
                    && p.viewport.height > 0
                    && p.viewport
                        .x
                        .checked_add(p.viewport.width)
                        .is_some_and(|end| end <= ram_width)
                    && p.viewport
                        .y
                        .checked_add(p.viewport.height)
                        .is_some_and(|end| end <= ram_height),
                "Display viewport is outside controller RAM"
            );
            ensure!(
                ROTATIONS.contains(&p.rotation_clockwise),
                "Invalid display rotation"
            );
            let mut properties = json!({});
            if epaper {
                let parameters: Epaper = serde_json::from_value(lcd.parameters.clone())?;
                if let Some(luts) = parameters.otp_luts {
                    ensure!(
                        luts.len() == 5
                            && luts
                                .iter()
                                .zip([56, 42, 42, 42, 42])
                                .all(|(lut, size)| lut.len() == size),
                        "OTP LUT sizes must be 56,42,42,42,42 bytes"
                    );
                    properties["otp_luts"] = json!(
                        luts.iter()
                            .flatten()
                            .map(|byte| format!("{byte:02x}"))
                            .collect::<String>()
                    );
                }
            } else {
                if lcd.model == "axs15231e" {
                    let p: AxsController = serde_json::from_value(lcd.parameters.clone())?;
                    properties["inverted"] = json!(p.panel_inverted);
                    properties["boot_te"] = json!(p.boot_te);
                } else {
                    let p: Controller = serde_json::from_value(lcd.parameters.clone())?;
                    properties["inverted"] = json!(p.panel_inverted);
                }
                let (bl_id, bl) = light.unwrap();
                let backlight: Active = serde_json::from_value(bl.parameters.clone())?;
                ensure!(backlight.active_level <= 1, "Invalid backlight polarity");
                properties["backlight_id"] = json!(bl_id);
                properties["backlight_pad"] = json!(self.chip_pad(&format!("{bl_id}.EN"))?);
                properties["backlight_active"] = json!(backlight.active_level);
            }
            let (width, height) = if p.rotation_clockwise % 180 == 0 {
                (p.viewport.width, p.viewport.height)
            } else {
                (p.viewport.height, p.viewport.width)
            };
            compiled["screen"] = json!({"width":width,"height":height,
                    "label":screen.label.as_deref().unwrap_or("屏幕")});
            let mut pads = BTreeMap::new();
            let ports: &[&str] = if quad {
                &["SCK", "D0", "D1", "D2", "D3", "CS", "RESET", "TE"]
            } else if epaper {
                &["SCK", "SDI", "CS", "DC", "RESET", "BUSY"]
            } else {
                &["SCK", "SDI", "CS", "DC", "RESET", "TE"]
            };
            for &port in ports {
                if lcd.model == "st7789" && matches!(port, "RESET" | "TE")
                    && self.net(&format!("{lcd_id}.{port}")).is_none() {
                    continue;
                }
                pads.insert(port, self.chip_pad(&format!("{lcd_id}.{port}"))?);
            }
            if quad {
                let routes = qspi_routes(&self.chip);
                for (signal, port) in ["SCK", "D0", "D1", "D2", "D3"].iter().enumerate() {
                    ensure!(routes.get(signal).is_some_and(|mask| mask & (1u64 << pads[port]) != 0),
                        "Unsupported video QSPI pad route for {port}");
                }
            }
            if epaper {
                ensure!(
                    pads.values().copied().collect::<BTreeSet<_>>().len() == 6,
                    "Electronic paper signal pads must be distinct"
                );
                let routes = spi_routes(&self.chip);
                let clock = pads["SCK"];
                let data = pads["SDI"];
                ensure!(
                    clock < 64
                        && data < 64
                        && routes
                            .iter()
                            .any(|(clocks, data_pads)| clocks & (1u64 << clock) != 0
                                && data_pads & (1u64 << data) != 0),
                    "Unsupported electronic-paper SPI pad route"
                );
            }
            plan["panel"] = json!({"id":screen_id,"controller_id":lcd_id,
                    "model":lcd.model,"pads":pads,"width":p.viewport.width,"height":p.viewport.height,
                    "x_offset":p.viewport.x,"y_offset":p.viewport.y,"rotation":p.rotation_clockwise});
            plan["panel"]
                .as_object_mut()
                .unwrap()
                .extend(properties.as_object().unwrap().clone());
        } else {
            ensure!(
                self.single("st7789")?.is_none()
                    && self.single("sc919")?.is_none()
                    && self.single("axs15231e")?.is_none()
                    && self.single("jd79651c")?.is_none()
                    && self.single("backlight")?.is_none(),
                "Display controller and backlight require a display panel"
            );
        }
        let parallel_camera = self.single("gc0328")?;
        let serial_camera = self.single("bf3901")?;
        ensure!(
            parallel_camera.is_none() || serial_camera.is_none(),
            "Only one camera is supported"
        );
        if let Some((id, camera)) = parallel_camera.or(serial_camera) {
            let p: Camera = serde_json::from_value(camera.parameters.clone())?;
            ensure!(
                ROTATIONS.contains(&p.rotation_clockwise),
                "Invalid camera rotation"
            );
            let mut pads = BTreeMap::new();
            let ports: &[&str] = if camera.model == "bf3901" {
                &["SCL", "SDA", "MCLK", "PCLK", "VSYNC", "D0"]
            } else {
                &["SCL", "SDA", "MCLK", "PCLK", "HSYNC", "VSYNC", "D0", "D1",
                  "D2", "D3", "D4", "D5", "D6", "D7"]
            };
            for &port in ports {
                pads.insert(port, self.chip_pad(&format!("{id}.{port}"))?);
            }
            if camera.model == "bf3901" {
                // LS26 SPI pin routes, in clock/MOSI order.
                let routes = [
                    (0x28202208208u64, 0x14101104104u64),
                    (0x802020820 | (1 << 17), 0x28201208208 | (1 << 15)),
                    (0x14102104104, 0x2004082082),
                ];
                ensure!(
                    self.chip != "venusa" && pads["MCLK"] == 26 &&
                    routes.iter().any(|(clock, data)|
                        clock & (1u64 << pads["PCLK"]) != 0 &&
                        data & (1u64 << pads["D0"]) != 0),
                    "Unsupported serial camera pad route"
                );
            }
            if self.chip == "venusa" && camera.model == "gc0328" {
                for &(port, allowed) in VENUSA_DVP_ROUTES {
                    ensure!(allowed.contains(&pads[port]), "Unsupported DVP pad route for {port}");
                }
            }
            for port in ["RESET", "PWDN"] {
                if self.net(&format!("{id}.{port}")).is_some() {
                    pads.insert(port, self.chip_pad(&format!("{id}.{port}"))?);
                }
            }
            plan["camera"] = json!({"model":camera.model,"pads":pads});
            compiled["camera"] = json!({"model":camera.model,"width":640,"height":480,
                "label":camera.label.as_deref().unwrap_or("摄像头"),"rotation_clockwise":p.rotation_clockwise});
        }
        for (id, device) in &self.devices {
            match device.model.as_str() {
                model if models::is_uart_modem(model) => {
                    let _: Nor = serde_json::from_value(device.parameters.clone())?;
                    ensure!(self.chip != "venusa" && plan.get("modem").is_none(),
                        "UART modems require one module and an LS26 UART adapter");
                    for port in ["TX", "RX"] {
                        let endpoint = format!("{id}.{port}");
                        let (_, net) = self.net(&endpoint).context("Unconnected modem port")?;
                        ensure!(net.endpoints.len() == 2,
                            "Modem UART requires a dedicated point-to-point net");
                    }
                    let tx = self.chip_pad(&format!("{id}.TX"))?;
                    let rx = self.chip_pad(&format!("{id}.RX"))?;
                    ensure!(UART2_MODULE_ROUTES.contains(&(tx, rx)), "Unsupported modem UART2 pad route");
                    plan["modem"] = json!({"id":id,"model":model,"TX":tx,"RX":rx});
                }
                "ls8500" => {
                    let _: Nor = serde_json::from_value(device.parameters.clone())?;
                    ensure!(self.chip != "venusa" && self.single("ls8500")?.is_some(),
                        "LS8500 requires an LS26 chip and one light sensor");
                    ensure!(self.chip_pad(&format!("{id}.INT"))? < 64, "LS8500 interrupt requires a chip pad");
                    plan["ls8500"] = json!({"id":id,
                        "SCL":self.chip_pad(&format!("{id}.SCL"))?,
                        "SDA":self.chip_pad(&format!("{id}.SDA"))?,
                        "INT":self.chip_pad(&format!("{id}.INT"))?});
                }
                "pwm-led" => {
                    let p: Indicator = serde_json::from_value(device.parameters.clone())?;
                    let pad = self.chip_pad(&format!("{id}.IN"))?;
                    ensure!(self.chip != "venusa" && [0, 1, 21].contains(&pad), "Unsupported PWM LED pad route");
                    ensure!(p.active_level <= 1, "Invalid indicator polarity");
                    if plan["pwm_leds"].is_null() { plan["pwm_leds"] = json!([]); }
                    let rows = plan["pwm_leds"].as_array_mut().unwrap();
                    ensure!(rows.len() < 8, "At most 8 PWM LEDs are supported");
                    rows.push(json!({"id":id,"pad":pad,"active_level":p.active_level}));
                    compiled["indicators"].as_array_mut().unwrap().push(json!({"id":id,
                        "label":device.label.as_deref().unwrap_or(id),"kind":"led","color":p.color,
                        "device":id,"property":"enabled","duty_property":"effective_duty"}));
                }
                "aw8737a" => {
                    let _: Nor = serde_json::from_value(device.parameters.clone())?;
                    ensure!(self.chip != "venusa" && self.single("aw8737a")?.is_some(),
                            "AW8737A requires an LS26 chip and one amplifier");
                    ensure!(self.single("audio-amplifier")?.is_none() && self.single("fs1815cn-v1")?.is_none(),
                            "Only one amplifier is supported");
                    ensure!(self.links.iter().any(|link| link.from == "chip.codec.dac"
                        && link.to == format!("{id}.analog")), "AW8737A requires Codec DAC analog input");
                    plan["amplifier"] = json!({"model":"aw8737a","id":id,
                        "pad":self.chip_pad(&format!("{id}.SHDN"))?,"active_level":1});
                }
                "fs1815cn-v1" => {
                    let _: Nor = serde_json::from_value(device.parameters.clone())?;
                    ensure!(self.chip != "venusa" && self.single("fs1815cn-v1")?.is_some(),
                        "FS1815 requires an LS26 chip and one amplifier");
                    ensure!(self.single("audio-amplifier")?.is_none(), "Only one amplifier is supported");
                    ensure!(self.links.iter().any(|link| link.from == "chip.codec.dac"
                        && link.to == format!("{id}.analog")), "FS1815 analog input is not connected");
                    plan["fs1815"] = json!({"id":id,
                        "SCL":self.chip_pad(&format!("{id}.SCL"))?,
                        "SDA":self.chip_pad(&format!("{id}.SDA"))?});
                    compiled["indicators"].as_array_mut().unwrap().push(json!({"id":id,
                        "label":device.label.as_deref().unwrap_or(id),"kind":"audio-amplifier",
                        "device":id,"property":"enabled"}));
                }
                "hold-reset" => {
                    let p: HoldReset = serde_json::from_value(device.parameters.clone())?;
                    ensure!(self.chip != "venusa" && self.single("hold-reset")?.is_some(),
                        "Hold reset requires one circuit and an LS26 reset input");
                    ensure!((1..=60000).contains(&p.hold_ms) && p.active_level <= 1,
                        "Invalid reset circuit timing or polarity");
                    let (_, output) = self.net(&format!("{id}.RESET_N"))
                        .context("Unconnected reset output")?;
                    ensure!(output.endpoints.len() == 2 && output.endpoints.iter().any(|e| e == "chip.RESET_N"),
                        "Hold reset output must connect to chip.RESET_N");
                    let (_, input) = self.net(&format!("{id}.KEY")).context("Unconnected reset key")?;
                    ensure!(input.endpoints.iter().any(|e| e.split_once('.').is_some_and(|(id, port)|
                        port == "OUT" && self.devices.get(id).is_some_and(|d| d.model == "button"))),
                        "Hold reset input requires a board button");
                    let pad = self.chip_pad(&format!("{id}.KEY"))?;
                    ensure!(pad < 64, "Hold reset input requires a chip pad");
                    plan["hold_reset"] = json!({"KEY":pad,"hold_ms":p.hold_ms,"active_low":p.active_level == 0});
                }
                "quadrature-encoder" => {
                    let p: Rotary = serde_json::from_value(device.parameters.clone())?;
                    ensure!([2, 4].contains(&p.edges_per_detent), "Encoder requires 2 or 4 edges per detent");
                    let a = self.chip_pad(&format!("{id}.A"))?;
                    let b = self.chip_pad(&format!("{id}.B"))?;
                    ensure!(a < 64 && b < 64 && a != b, "Encoder requires two distinct chip pads");
                    let rows = plan["rotaries"].as_array_mut().unwrap();
                    ensure!(rows.len() < 4, "At most 4 rotary encoders are supported");
                    rows.push(json!({"id":id,"A":a,"B":b,"edges_per_detent":p.edges_per_detent}));
                    compiled["rotaries"].as_array_mut().unwrap().push(json!({"id":id,
                        "label":device.label.as_deref().unwrap_or(id),"edges_per_detent":p.edges_per_detent}));
                    compiled["runtime"]["capabilities"]["rotary"] = json!(true);
                }
                "button" => {
                    let p: Button = serde_json::from_value(device.parameters.clone())?;
                    ensure!(
                        p.pressed_level <= 1
                            && p.released_level <= 1
                            && p.pressed_level != p.released_level,
                        "Invalid button polarity"
                    );
                    let pad = self.chip_pad(&format!("{id}.OUT"))?;
                    compiled["buttons"].as_array_mut().unwrap().push(json!({"id":id,
                        "label":device.label.as_deref().unwrap_or(id),"bank":if pad < 32 {"A"} else {"B"},
                        "pin":pad%32,"endpoint":pad,"active_low":p.pressed_level==0}));
                    let index = plan["buttons"].as_array().unwrap().len();
                    plan["buttons"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"id":id,"pad":pad,
                        "pressed_level":p.pressed_level,"released_level":p.released_level}));
                    compiled["runtime"]["buttons"][id] = json!(format!("x-lisa-button-{index}"));
                }
                "led" | "audio-amplifier" | "signal-probe" => {
                    let p: Indicator = if device.model == "audio-amplifier" {
                        let amp: Amplifier = serde_json::from_value(device.parameters.clone())?;
                        ensure!(plan["amplifier"].is_null(), "Only one amplifier is supported");
                        if let Some(enabled) = amp.fixed_enable {
                            ensure!(self.net(&format!("{id}.IN")).is_none() && amp.active_level.is_none(),
                                "Fixed amplifier enable cannot also use a GPIO or polarity");
                            plan["amplifier"] = json!({"enabled":enabled});
                            continue;
                        }
                        Indicator {active_level: amp.active_level.context("GPIO amplifier requires active_level")?, color: amp.color}
                    } else {
                        serde_json::from_value(device.parameters.clone())?
                    };
                    ensure!(p.active_level <= 1, "Invalid indicator polarity");
                    let pad = self.chip_pad(&format!("{id}.IN"))?;
                    compiled["indicators"].as_array_mut().unwrap().push(json!({"id":id,
                        "label":device.label.as_deref().unwrap_or(id),"kind":if device.model=="signal-probe" {"signal"} else {&device.model},
                        "bank":if pad<32 {"A"} else {"B"},"pin":pad%32,"active_low":p.active_level==0,
                        "color":p.color}));
                    if pad >= 64 {
                        let pin = pad - 64;
                        let row = compiled["indicators"]
                            .as_array_mut()
                            .unwrap()
                            .last_mut()
                            .unwrap();
                        row["device"] = json!(self.expander()?.context("Missing GPIO expander")?.0);
                        row["bank"] = json!(char::from(b'A' + pin / 8).to_string());
                        row["pin"] = json!(pin % 8);
                    }
                    if device.model == "audio-amplifier" {
                        ensure!(
                            plan["amplifier"].is_null(),
                            "Only one amplifier is supported"
                        );
                        plan["amplifier"] = json!({"pad":pad,"active_level":p.active_level});
                    }
                }
                "resistor-keypad" => {
                    ensure!(
                        self.single("resistor-keypad")?.is_some(),
                        "This chip has no keypad ADC adapter"
                    );
                    let p: Keypad = serde_json::from_value(device.parameters.clone())?;
                    let pad = self.chip_pad(&format!("{id}.OUT"))?;
                    let channel = adc_channel(&self.chip, pad)?;
                    ensure!(
                        p.supply_mv <= 3600
                            && p.supply_mv > 0
                            && p.pull_up_ohms > 0
                            && p.pull_up_ohms <= 1_000_000
                            && !p.keys.is_empty(),
                        "Invalid analog keypad"
                    );
                    plan["keypad"] = json!({"channel":channel,"supply_uv":p.supply_mv*1000,"pull_up_ohms":p.pull_up_ohms});
                    for key in p.keys {
                        ensure!(
                            identifier(&key.id) && key.resistance_ohms <= 1_000_000,
                            "Invalid keypad key"
                        );
                        let index = plan["buttons"].as_array().unwrap().len();
                        compiled["buttons"]
                            .as_array_mut()
                            .unwrap()
                            .push(json!({"id":key.id,
                            "label":key.label,"bank":if pad<32 {"A"} else {"B"},"pin":pad%32,
                            "kind":"adc","channel":channel,"active_low":true}));
                        plan["buttons"]
                            .as_array_mut()
                            .unwrap()
                            .push(json!({"id":key.id,"pad":pad,
                            "pressed_level":0,"released_level":1,"resistance_ohms":key.resistance_ohms}));
                        compiled["runtime"]["buttons"][&key.id] =
                            json!(format!("x-lisa-button-{index}"));
                    }
                }
                "cst328" | "sc919-touch-v1" | "axs15231e-touch-ve4" | "cst836u" => {
                    let axs = device.model == "axs15231e-touch-ve4";
                    let cst = if device.model == "cst836u" {
                        Some(serde_json::from_value::<Cst836u>(device.parameters.clone())?)
                    } else { None };
                    let (width, height, rotation) = if axs {
                        let p: AxsTouch = serde_json::from_value(device.parameters.clone())?;
                        ensure!((1..=4096).contains(&p.width) && (1..=4096).contains(&p.height), "Invalid touch dimensions");
                        (p.width, p.height, p.rotation_clockwise)
                    } else if let Some(p) = &cst {
                        ensure!((1..=4096).contains(&p.width) && (1..=4096).contains(&p.height), "Invalid touch dimensions");
                        ensure!((8..=0x77).contains(&p.address), "Invalid touch address");
                        (p.width, p.height, p.rotation_clockwise)
                    } else {
                        let p: Touch = serde_json::from_value(device.parameters.clone())?;
                        (240, 320, p.rotation_clockwise)
                    };
                    ensure!(
                        ROTATIONS.contains(&rotation),
                        "Invalid touch rotation"
                    );
                    let scl = self.chip_pad(&format!("{id}.SCL"))?;
                    let sda = self.chip_pad(&format!("{id}.SDA"))?;
                    let irq = self.chip_pad(&format!("{id}.INT"))?;
                    plan["touch"] = json!({"SCL":scl,"SDA":sda,"INT":irq});
                    if device.model == "sc919-touch-v1" || axs {
                        ensure!(
                            self.chip != "venusa",
                            "This touch controller is not supported on VenusA"
                        );
                        plan["touch"]["model"] = json!(device.model);
                        plan["touch"]["RESET"] = json!(self.chip_pad(&format!("{id}.RESET"))?);
                    }
                    if let Some(p) = &cst {
                        plan["touch"]["model"] = json!(device.model);
                        plan["touch"]["address"] = json!(p.address);
                        if let Some(id) = p.chip_type { plan["touch"]["chip_type"] = json!(id); }
                        if self.net(&format!("{id}.RESET")).is_some() {
                            plan["touch"]["RESET"] = json!(self.chip_pad(&format!("{id}.RESET"))?);
                        }
                    }
                    if axs || cst.is_some() {
                        plan["touch"]["width"] = json!(width);
                        plan["touch"]["height"] = json!(height);
                    }
                    compiled["touch"] = json!({"model":device.model,"address":format!("0x{:02x}", cst.as_ref().map(|p| p.address).unwrap_or(if axs {0x3b} else if device.model == "cst328" {0x1d} else {0x28})),"width":width,
                        "height":height,"rotation_clockwise":rotation,
                        "label":device.label.as_deref().unwrap_or("触摸屏")});
                    compiled["runtime"]["touch_property"] = json!("x-lisa-touch");
                }
                _ => {}
            }
        }
        let mut button_ids = BTreeSet::new();
        for b in plan["buttons"].as_array().unwrap() {
            ensure!(
                button_ids.insert(b["id"].as_str().unwrap()),
                "Duplicate button ID"
            );
        }
        let ids: Vec<_> = plan["buttons"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["id"].clone())
            .collect();
        ensure!(ids.len() <= 16, "At most 16 buttons are supported");
        compiled["runtime"]["button_sequence_ids"] = json!(ids);
        if ids.is_empty() {
            compiled["runtime"]["capabilities"]["button_sequence"] = json!(false);
        }
        if let Some((id, slot)) = self.single("sd-card-slot")? {
            let parameters: Slot = serde_json::from_value(slot.parameters.clone())?;
            ensure!(
                parameters.detect_active_level <= 1,
                "Invalid SD detect polarity"
            );
            let mut pads = BTreeMap::new();
            for port in ["CLK", "CMD", "DAT0", "DAT1", "DAT2", "DAT3"] {
                pads.insert(port, self.chip_pad(&format!("{id}.{port}"))?);
            }
            let expected = sd_pads(&self.chip);
            for (port, expected) in ["CLK", "CMD", "DAT0", "DAT1", "DAT2", "DAT3"]
                .iter()
                .zip(expected)
            {
                ensure!(
                    pads[port] == expected,
                    "Unsupported SD physical pad route: {port}"
                );
            }
            plan["sd"] = json!({"pads":pads,"card_detect":false});
            if let Some((_, net)) = self.net(&format!("{id}.CD")) {
                if net.endpoints.len() == 2 && net.endpoints.iter().any(|e| e == "chip.SD_CD") {
                    ensure!(
                        self.chip != "venusa",
                        "VenusA SD controller detection input is unavailable"
                    );
                    plan["sd"]["card_detect"] = json!(true);
                } else {
                    let endpoint = self.chip_pad(&format!("{id}.CD"))?;
                    plan["sd"]["detect_endpoint"] = json!(endpoint);
                    plan["sd"]["detect_active_level"] = json!(parameters.detect_active_level);
                }
            }
            compiled["runtime"]["capabilities"]["sd"] = json!(true);
        }
        for (id, input) in &self.inputs {
            let input_id = id;
            ensure!(identifier(id) && !id.contains('-'), "Invalid input ID");
            let row = match input {
                Stimulus::Illuminance { device, description, unit, range, default } => {
                    ensure!(unit == "lux" && range.min == 0 && range.max > 0
                        && range.max <= 60000 && *default <= range.max,
                        "Invalid illuminance range or unit");
                    let sensor = self.devices.get(device).context("Unknown light sensor")?;
                    ensure!(sensor.model == "ls8500", "Device has no illuminance input");
                    json!({"id":id,"label":sensor.label.as_deref().unwrap_or(device),
                        "description":description,"type":"illuminance","device":device,
                        "default":default,"max":range.max})
                }
                Stimulus::Digital {
                    net,
                    description,
                    default,
                } => {
                    let n = self.nets.get(net).context("Unknown input net")?;
                    ensure!(
                        n.endpoints.len() == 1,
                        "Digital stimulus requires one unowned input pin"
                    );
                    let pin = self.chip_pad(&n.endpoints[0])?;
                    json!({"id":id,"label":net,"description":description,"type":"digital",
                        "pin":pin,"endpoint":n.endpoints[0],"default":default})
                }
                Stimulus::Voltage {
                    net,
                    description,
                    unit,
                    range,
                    default,
                } => {
                    ensure!(
                        unit == "mV" && range.min == 0 && *default <= range.max,
                        "Invalid voltage range or unit"
                    );
                    let n = self.nets.get(net).context("Unknown input net")?;
                    ensure!(
                        n.endpoints.len() == 1,
                        "Voltage stimulus requires one analog input endpoint"
                    );
                    let (id, port) = n.endpoints[0]
                        .split_once('.')
                        .context("Invalid analog endpoint")?;
                    let (pin, numerator, denominator, label) = if self
                        .devices
                        .get(id)
                        .is_some_and(|d| d.model == "voltage-divider")
                        && port == "IN"
                    {
                        let p: Divider =
                            serde_json::from_value(self.devices[id].parameters.clone())?;
                        (
                            self.chip_pad(&format!("{id}.OUT"))?,
                            p.numerator,
                            p.denominator,
                            self.net(&format!("{id}.OUT")).unwrap().0,
                        )
                    } else {
                        (self.chip_pad(&n.endpoints[0])?, 1, 1, net.as_str())
                    };
                    let (channel, device) = if pin < 64 {
                        (adc_channel(&self.chip, pin)?, None)
                    } else {
                        (
                            EXTIO_ADC_PINS
                                .iter()
                                .position(|p| *p == pin)
                                .context("EXTIO pin has no ADC route")?
                                as u8,
                            Some(self.single(EXTIO)?.context("Selected expander has no ADC input")?.0),
                        )
                    };
                    let mut row = json!({"id":id,"label":label,"description":description,"type":"voltage",
                        "channel":channel,"default":default,"max":range.max,
                        "divider_numerator":numerator,"divider_denominator":denominator});
                    row["id"] = json!(input_id);
                    if let Some(device) = device {
                        row["device"] = json!(device);
                    }
                    row
                }
            };
            compiled["inputs"].as_array_mut().unwrap().push(row);
        }
        // No net may silently disappear from the assembly plan.
        let used_models = [
            "spi-nor",
            "st7789",
            "jd79651c",
            "sc919",
            "axs15231e",
            "backlight",
            "button",
            "quadrature-encoder",
            "hold-reset",
            "led",
            "pwm-led",
            "ls8500",
            "signal-probe",
            "audio-amplifier",
            "aw8737a",
            "fs1815cn-v1",
            "gc0328",
            "bf3901",
            "sd-card-slot",
            "voltage-divider",
            "resistor-keypad",
            "cst328",
            "cst836u",
            "sc919-touch-v1",
            "axs15231e-touch-ve4",
            "husb320-ba",
            EXTIO, GXA574,
        ];
        for net in self.nets.values() {
            ensure!(
                net.pull.is_some()
                    || net.endpoints.iter().any(|e| !e.starts_with("chip."))
                    || self.inputs.values().any(|i| match i {
                        Stimulus::Illuminance { .. } => false,
                        Stimulus::Digital { net: n, .. } | Stimulus::Voltage { net: n, .. } =>
                            self.nets.get(n).is_some_and(|v| std::ptr::eq(v, net)),
                    }),
                "A net without a device or stimulus has no modeled receiver"
            );
        }
        for d in self.devices.values() {
            ensure!(
                used_models.contains(&d.model.as_str()) || d.model == "display-panel"
                    || models::is_uart_modem(&d.model),
                "Unassembled device model"
            );
        }
        Ok(plan)
    }
}

fn adc_channel(chip: &str, pad: u8) -> Result<u8> {
    if chip == "venusa" {
        return match pad {
            // FIFO channels: VBAT, temperature, KeySense, VIN0..2.
            // PB0 is KeySense; PB1..3 carry VIN0..2.
            32..=35 => Ok(pad - 30),
            _ => bail!("Pad has no GPADC VIN route"),
        };
    }
    // LS26 User Manual v1.0, Appendix ana_iomux: PB2..PB7 -> VIN0..VIN5.
    // GPADC result channels 0..3 are internal sources, so VIN0 starts at 4.
    Ok(match pad {
        34..=39 => pad - 30,
        _ => bail!("Pad has no GPADC VIN route"),
    })
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Nor {}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct SerialNor {
    #[schemars(range(min = 65536, max = 16777216))]
    capacity_bytes: usize,
    #[schemars(range(max = 1))]
    chip_select: u8,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Slot {
    #[serde(default)]
    #[schemars(range(max = 1))]
    detect_active_level: u8,
}

fn gxa574_address() -> u8 { 0x20 }

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Gxa574 {
    #[serde(default = "gxa574_address")]
    #[schemars(schema_with = "models::gxa574_address_schema")]
    address: u8,
}

fn extio_address() -> u8 {
    0x6c
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Extio {
    #[serde(default = "extio_address")]
    #[schemars(schema_with = "models::extio_address_schema")]
    address: u8,
}

fn typec_address() -> u8 {
    0x31
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct TypeC {
    #[serde(default = "typec_address")]
    #[schemars(schema_with = "models::typec_address_schema")]
    address: u8,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Keypad {
    /// Supply voltage in millivolts.
    #[schemars(range(min = 1, max = 3600))]
    supply_mv: u32,
    #[schemars(range(min = 1, max = 1000000))]
    pull_up_ohms: u32,
    #[schemars(length(min = 1, max = 16))]
    keys: Vec<AnalogKey>,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct AnalogKey {
    id: String,
    label: String,
    #[schemars(range(max = 1000000))]
    resistance_ohms: u32,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Touch {
    #[serde(default)]
    #[schemars(schema_with = "models::rotation_schema")]
    rotation_clockwise: u32,
}

fn cst836u_address() -> u8 { 0x15 }

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Cst836u {
    #[schemars(range(min = 1, max = 4096))]
    width: u32,
    #[schemars(range(min = 1, max = 4096))]
    height: u32,
    #[serde(default = "cst836u_address")]
    #[schemars(range(min = 8, max = 119))]
    address: u8,
    #[serde(default)]
    chip_type: Option<u16>,
    #[serde(default)]
    #[schemars(schema_with = "models::rotation_schema")]
    rotation_clockwise: u32,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Panel {
    viewport: Viewport,
    #[serde(default)]
    #[schemars(schema_with = "models::rotation_schema")]
    rotation_clockwise: u32,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Viewport {
    #[schemars(range(max = 239))]
    x: u32,
    #[schemars(range(max = 719))]
    y: u32,
    #[schemars(range(min = 1, max = 240))]
    width: u32,
    #[schemars(range(min = 1, max = 720))]
    height: u32,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct AxsTouch {
    #[schemars(range(min = 1, max = 4096))]
    width: u32,
    #[schemars(range(min = 1, max = 4096))]
    height: u32,
    #[serde(default)]
    #[schemars(schema_with = "models::rotation_schema")]
    rotation_clockwise: u32,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct AxsController {
    #[serde(default)]
    panel_inverted: bool,
    #[serde(default)]
    boot_te: bool,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Controller {
    #[serde(default)]
    panel_inverted: bool,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Epaper {
    #[serde(default)]
    #[schemars(length(min = 5, max = 5))]
    otp_luts: Option<Vec<Vec<u8>>>,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Active {
    #[schemars(range(max = 1))]
    active_level: u8,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Button {
    #[schemars(range(max = 1))]
    pressed_level: u8,
    #[schemars(range(max = 1))]
    released_level: u8,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct HoldReset {
    #[schemars(range(min = 1, max = 60000))]
    hold_ms: u32,
    #[schemars(range(max = 1))]
    active_level: u8,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Rotary {
    #[schemars(schema_with = "models::rotary_edges_schema")]
    edges_per_detent: u8,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Indicator {
    #[schemars(range(max = 1))]
    active_level: u8,
    #[serde(default)]
    color: Option<String>,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Amplifier {
    #[serde(default)]
    #[schemars(range(max = 1))]
    active_level: Option<u8>,
    #[serde(default)]
    fixed_enable: Option<bool>,
    #[serde(default)]
    color: Option<String>,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Camera {
    #[serde(default)]
    #[schemars(schema_with = "models::rotation_schema")]
    rotation_clockwise: u32,
}
#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Divider {
    #[schemars(range(min = 1, max = 1000000))]
    numerator: u32,
    #[schemars(range(min = 1, max = 1000000))]
    denominator: u32,
}

/// Model ports and parameters for clients composing board files.
pub fn models() -> Value {
    models::descriptions()
}

pub fn schema() -> Value {
    let mut schema = serde_json::to_value(schemars::schema_for!(Board)).unwrap();
    schema["properties"]["schema_version"]["const"] = json!(1);
    schema["properties"]["chip"]["enum"] = json!(SUPPORTED_CHIPS);
    models::apply_parameter_schemas(&mut schema);
    schema
}

pub fn compile(value: &Value) -> Result<Value> {
    serde_json::from_value::<Board>(value.clone())?.compile()
}

pub(crate) fn flash_devices(value: &Value) -> Result<Vec<crate::storage::FlashDevice>> {
    let board: Board = serde_json::from_value(source(value).clone())?;
    board.flash_devices()
}

pub fn source(value: &Value) -> &Value {
    value.get("definition").unwrap_or(value)
}

/// Digital pad identities and their declared board-net connections.
pub fn trace_sources(compiled: &Value) -> Result<Value> {
    let board: Board = serde_json::from_value(source(compiled).clone())?;
    let mut pins = BTreeMap::new();
    for bank in ['A', 'B'] {
        for pin in 0..32 {
            let id = format!("chip.P{bank}{pin}");
            if let Ok(endpoint) = pad(&id, &board.chip) { pins.insert(id, endpoint); }
        }
    }
    for (id, device) in &board.devices {
        if expander_model(&device.model) {
            for port in ports(&device.model)? {
                let endpoint = expander_pin(&device.model, port);
                if let Some(endpoint) = endpoint {
                    pins.insert(format!("{id}.{port}"), endpoint);
                }
            }
        }
    }
    Ok(json!(pins.into_iter().map(|(id, endpoint)| {
        let nets: Vec<_> = board.nets.iter().filter(|(_, net)| net.endpoints.contains(&id))
            .map(|(name, _)| name.clone()).collect();
        let connections: BTreeSet<_> = board.nets.values()
            .filter(|net| net.endpoints.contains(&id))
            .flat_map(|net| net.endpoints.iter().filter(|other| **other != id).cloned()).collect();
        json!({"id":id,"endpoint":endpoint,"type":"digital","nets":nets,"connections":connections})
    }).collect::<Vec<_>>()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn epaper_board() -> Value {
        json!({
            "schema_version":1,"id":"paper-test","name":"Paper test","chip":"ls2684",
            "storage":{"flash_bytes":16777216},
            "devices":{
                "driver":{"model":"jd79651c","parameters":{}},
                "paper":{"model":"display-panel","parameters":{
                    "viewport":{"x":0,"y":0,"width":16,"height":8},"rotation_clockwise":90}}
            },
            "nets":{
                "SCK":{"endpoints":["chip.PA25","driver.SCK"]},
                "SDI":{"endpoints":["chip.PA24","driver.SDI"]},
                "CS":{"endpoints":["chip.PA22","driver.CS"]},
                "DC":{"endpoints":["chip.PA23","driver.DC"]},
                "RESET":{"endpoints":["chip.PB9","driver.RESET"]},
                "BUSY":{"endpoints":["chip.PA27","driver.BUSY"]}
            },
            "links":[{"from":"driver.pixels","to":"paper.pixels"}]
        })
    }

    #[test]
    fn epaper_assembly_has_real_busy_and_no_backlight() {
        let raw = epaper_board();
        let board = compile(&raw).unwrap();
        assert_eq!(board["screen"]["width"], 8);
        assert_eq!(board["screen"]["height"], 16);
        let plan = &board["assembly"]["panel"];
        assert_eq!(plan["model"], "jd79651c");
        assert_eq!(plan["pads"]["BUSY"], 27);
        assert!(plan["backlight_pad"].is_null());
        assert!(plan["otp_luts"].is_null());
        let mut raw = raw.clone();
        raw["devices"]["driver"]["parameters"]["otp_luts"] =
            json!([vec![0u8;56],vec![0u8;42],vec![0u8;42],vec![0u8;42],vec![0u8;42]]);
        assert_eq!(compile(&raw).unwrap()["assembly"]["panel"]["otp_luts"]
            .as_str().unwrap().len(), 448);
        raw["devices"]["driver"]["parameters"]["otp_luts"][0] = json!([0]);
        assert!(compile(&raw).is_err());
        for chip in ["ls2663", "venusa"] {
            let mut raw = epaper_board();
            raw["chip"] = json!(chip);
            if chip == "venusa" {
                raw["nets"]["SCK"]["endpoints"][0] = json!("chip.PA16");
                raw["nets"]["SDI"]["endpoints"][0] = json!("chip.PA19");
            }
            assert!(compile(&raw).is_ok());
        }
    }

    #[test]
    fn epaper_rejects_unwired_busy_mixed_controllers_and_wrong_spi() {
        let mut raw = epaper_board();
        raw["nets"].as_object_mut().unwrap().remove("BUSY");
        assert!(compile(&raw).is_err());
        let mut raw = epaper_board();
        raw["nets"]["SCK"]["endpoints"][0] = json!("chip.PA0");
        assert!(compile(&raw).is_err());
        let mut raw = epaper_board();
        raw["devices"]["lamp"] = json!({"model":"backlight","parameters":{"active_level":1}});
        assert!(compile(&raw).is_err());
        let mut raw = epaper_board();
        raw["devices"]["lcd"] = json!({"model":"st7789","parameters":{}});
        assert!(compile(&raw).is_err());
        let mut raw = epaper_board();
        raw["devices"]["paper"]["parameters"]["viewport"]["width"] = json!(177);
        assert!(compile(&raw).is_err());
    }

    fn example() -> Value {
        serde_json::from_str(include_str!("../../../examples/boards/mini-custom.json")).unwrap()
    }

    #[test]
    fn illuminance_reaches_one_optical_sensor_and_rejects_invalid_sources() {
        let mut board = json!({"schema_version":1,"id":"light-test","name":"Light",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"ambient":{"model":"ls8500","parameters":{}}},
            "nets":{"scl":{"endpoints":["chip.PB1","ambient.SCL"]},
                    "sda":{"endpoints":["chip.PB0","ambient.SDA"]},
                    "irq":{"endpoints":["chip.PB2","ambient.INT"]}},
            "inputs":{"light":{"type":"illuminance","device":"ambient","unit":"lux",
                "range":{"min":0,"max":60000},"default":550}}});
        let compiled = compile(&board).unwrap();
        assert_eq!(compiled["assembly"]["ls8500"], json!({"id":"ambient","SCL":33,"SDA":32,"INT":34}));
        assert_eq!(crate::signals::physical(&compiled, &Value::Null).unwrap()["illuminance_lux"]["ambient"], 550);
        let changed = crate::signals::change(&compiled, &Value::Null, &json!({"light":1100})).unwrap();
        assert_eq!(crate::signals::state(&compiled, &changed).unwrap()[0]["unit"], "lux");
        assert_eq!(crate::signals::physical(&compiled, &changed).unwrap()["illuminance_lux"]["ambient"], 1100);
        for value in [json!(-1),json!(60001),json!(true),json!(1.5)] {
            assert!(crate::signals::change(&compiled, &Value::Null, &json!({"light":value})).is_err());
        }
        let restored = crate::signals::change(&compiled, &changed, &json!({"light":null})).unwrap();
        assert_eq!(crate::signals::physical(&compiled, &restored).unwrap()["illuminance_lux"]["ambient"],550);
        board["inputs"]["duplicate"] = board["inputs"]["light"].clone();
        assert!(compile(&board).is_err());
        board["inputs"].as_object_mut().unwrap().remove("duplicate");
        board["inputs"]["light"]["device"] = json!("unknown"); assert!(compile(&board).is_err());
        board["inputs"]["light"]["device"] = json!("ambient");
        board["devices"]["ambient"]["parameters"]["gain"] = json!(2); assert!(compile(&board).is_err());
        board["devices"]["ambient"]["parameters"] = json!({});
        board["nets"].as_object_mut().unwrap().remove("irq"); assert!(compile(&board).is_err());
    }

    #[test]
    fn pwm_led_declares_duty_source_and_checks_physical_route() {
        let mut board = json!({"schema_version":1,"id":"led-test","name":"LED",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"lamp":{"model":"pwm-led","parameters":{"active_level":1}}},
            "nets":{"drive":{"endpoints":["chip.PA1","lamp.IN"]}}});
        let compiled = compile(&board).unwrap();
        assert_eq!(compiled["assembly"]["pwm_leds"][0], json!({"id":"lamp","pad":1,"active_level":1}));
        assert_eq!(compiled["indicators"][0]["duty_property"], "effective_duty");
        board["nets"]["drive"]["endpoints"][0] = json!("chip.PA2");
        assert!(compile(&board).is_err());
        board["nets"]["drive"]["endpoints"][0] = json!("chip.PA1");
        board["chip"] = json!("venusa");
        assert!(compile(&board).is_err());
    }

    #[test]
    fn fs1815_requires_analog_link_and_unique_amplifier() {
        let mut board = json!({"schema_version":1,"id":"amp-test","name":"Amplifier",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"speaker":{"model":"fs1815cn-v1","parameters":{}}},
            "nets":{"scl":{"endpoints":["chip.PB1","speaker.SCL"]},
                    "sda":{"endpoints":["chip.PB0","speaker.SDA"]}},
            "links":[{"from":"chip.codec.dac","to":"speaker.analog"}]});
        let compiled = compile(&board).unwrap();
        assert_eq!(compiled["audio"], true);
        assert_eq!(compiled["assembly"]["fs1815"], json!({"id":"speaker","SCL":33,"SDA":32}));
        assert_eq!(compiled["indicators"][0]["property"], "enabled");
        board["links"] = json!([]);
        assert!(compile(&board).is_err());
        board["links"] = json!([{"from":"chip.codec.dac","to":"speaker.analog"}]);
        board["devices"]["speaker"]["parameters"]["gain"] = json!(1);
        assert!(compile(&board).is_err());
        board["devices"]["speaker"]["parameters"] = json!({});
        board["devices"]["amp"] = json!({"model":"audio-amplifier","parameters":{"active_level":1}});
        board["nets"]["amp"] = json!({"endpoints":["chip.PA1","amp.IN"]});
        assert!(compile(&board).is_err());
    }

    #[test]
    fn rotary_requires_two_owned_chip_pads_and_valid_geometry() {
        let valid = json!({"schema_version":1,"id":"rotary-test","name":"Rotary",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"knob":{"model":"quadrature-encoder","parameters":{"edges_per_detent":2}}},
            "nets":{"A":{"endpoints":["chip.PA4","knob.A"],"pull":"up"},
                "B":{"endpoints":["chip.PA5","knob.B"],"pull":"up"}},"links":[]});
        for chip in ["ls2684", "ls2663", "venusa"] {
            let mut raw = valid.clone(); raw["chip"] = json!(chip);
            let compiled = compile(&raw).unwrap();
            assert_eq!(compiled["runtime"]["capabilities"]["rotary"], true);
            assert_eq!(compiled["assembly"]["rotaries"][0]["A"], 4);
        }
        for (path, value) in [
            ("/devices/knob/parameters/edges_per_detent", json!(3)),
            (
                "/devices/knob/parameters",
                json!({"edges_per_detent":2,"unknown":1}),
            ),
            ("/nets/B/endpoints/0", json!("chip.PA4")),
            ("/nets/B/endpoints", json!(["knob.B"])),
            ("/nets/B/endpoints/1", json!("knob.C")),
        ] {
            let mut bad = valid.clone(); *bad.pointer_mut(path).unwrap() = value;
            assert!(compile(&bad).is_err(), "accepted {path}");
        }
        let mut bad = valid.clone();
        bad["inputs"] = json!({"conflict":{"type":"digital","net":"A","default":true}});
        assert!(compile(&bad).is_err());
    }

    #[test]
    fn secondary_nor_requires_capacity_bus_and_chip_select() {
        let valid = json!({"schema_version":1,"id":"dual-nor","name":"Dual NOR",
            "chip":"ls2684",
            "devices":{
                "first":{"model":"spi-nor","parameters":{"capacity_bytes":8388608,"chip_select":0}},
                "second":{"model":"spi-nor","parameters":{"capacity_bytes":4194304,"chip_select":1}}},
            "nets":{"CS1":{"endpoints":["chip.PA10","second.CS"]}},
            "links":[{"from":"chip.flash.data","to":"first.bus"},
                     {"from":"chip.flash.data","to":"second.bus"}]});
        assert_eq!(compile(&valid).unwrap()["assembly"]["nor"][1]["capacity_bytes"], 4194304);
        for pin in [10, 11] {
            let mut routed = valid.clone();
            routed["nets"]["CS1"]["endpoints"][0] = json!(format!("chip.PA{pin}"));
            assert_eq!(compile(&routed).unwrap()["assembly"]["nor_cs1"]["CS"], pin);
        }
        for (path, value) in [
            ("/devices/second/parameters/capacity_bytes", json!(3000000)),
            ("/chip", json!("venusa")),
            ("/nets/CS1/endpoints/0", json!("chip.PA9")),
            ("/links/0/from", json!("chip.unknown")),
            ("/devices/second/parameters", json!({"capacity":8})),
            ("/links", json!([])),
        ] {
            let mut invalid = valid.clone();
            *invalid.pointer_mut(path).unwrap() = value;
            assert!(compile(&invalid).is_err(), "accepted {path}");
        }
    }

    #[test]
    fn cst836u_geometry_identity_and_optional_reset() {
        let mut board: Value = serde_json::from_str(
            include_str!("../../../boards/venusa-rd-evb.json")).unwrap();
        board["devices"]["touch"] = json!({"model":"cst836u",
            "parameters":{"width":240,"height":320,"rotation_clockwise":90}});
        board["devices"].as_object_mut().unwrap().remove("pa");
        board["nets"].as_object_mut().unwrap().remove("PA_EN");
        for signal in ["SCL", "SDA"] {
            let net = board["nets"].as_object_mut().unwrap().values_mut().find(|net|
                net["endpoints"].as_array().unwrap().contains(&json!(format!("camera.{signal}")))).unwrap();
            net["endpoints"].as_array_mut().unwrap().push(json!(format!("touch.{signal}")));
        }
        board["nets"]["TOUCH_INT"] = json!({"endpoints":["chip.PA0","touch.INT"],"pull":"up"});
        let v = compile(&board).unwrap();
        assert_eq!(v["touch"]["address"], "0x15");
        assert_eq!(v["touch"]["rotation_clockwise"], 90);
        assert!(v["assembly"]["touch"].get("RESET").is_none());
        assert!(v["assembly"]["touch"].get("chip_type").is_none());
        board["devices"]["touch"]["parameters"]["address"] = json!(0x21);
        assert!(compile(&board).is_err()); // Collision with the shared camera.
        board["devices"]["touch"]["parameters"]["address"] = json!(0x16);
        board["devices"]["touch"]["parameters"]["chip_type"] = json!(0x1234);
        assert_eq!(compile(&board).unwrap()["assembly"]["touch"]["chip_type"], 0x1234);
        board["devices"]["touch"]["parameters"]["width"] = json!(4097);
        assert!(compile(&board).is_err());
    }

    #[test]
    fn touch_requires_reset_and_one_controller() {
        let valid = json!({"schema_version":1,"id":"touch-test","name":"Touch",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"touch":{"model":"sc919-touch-v1","parameters":{"rotation_clockwise":270}}},
            "nets":{"SCL":{"endpoints":["chip.PA20","touch.SCL"]},
                "SDA":{"endpoints":["chip.PA21","touch.SDA"]},
                "INT":{"endpoints":["chip.PA19","touch.INT"]},
                "RESET":{"endpoints":["chip.PA22","touch.RESET"],"pull":"up"}},"links":[]});
        let mut axs = valid.clone();
        axs["devices"]["touch"] = json!({"model":"axs15231e-touch-ve4",
            "parameters":{"width":180,"height":720,"rotation_clockwise":270}});
        let compiled = compile(&axs).unwrap();
        assert_eq!(compiled["assembly"]["touch"]["width"], 180);
        assert_eq!(compiled["touch"]["height"], 720);
        assert_eq!(compiled["touch"]["address"], "0x3b");
        for value in [0, 4097] {
            axs["devices"]["touch"]["parameters"]["height"] = json!(value);
            assert!(compile(&axs).is_err());
        }
        for chip in ["ls2663", "ls2684"] {
            let mut raw = valid.clone(); raw["chip"] = json!(chip);
            let compiled = compile(&raw).unwrap();
            assert_eq!(compiled["assembly"]["touch"]["RESET"], 22);
            assert_eq!(compiled["touch"]["model"], "sc919-touch-v1");
            assert_eq!(compiled["runtime"]["touch_property"], "x-lisa-touch");
        }
        for (path, value) in [
            ("/chip", json!("venusa")),
            ("/nets/RESET/endpoints", json!(["chip.PA22"])),
            ("/nets/SDA/endpoints/0", json!("chip.PA20")),
            ("/devices/touch/parameters", json!({"protocol_version":2})),
        ] {
            let mut bad = valid.clone(); *bad.pointer_mut(path).unwrap() = value;
            assert!(compile(&bad).is_err(), "accepted {path}");
        }
        let mut bad = valid.clone();
        bad["devices"]["other"] = json!({"model":"cst328","parameters":{}});
        for port in ["SCL", "SDA", "INT"] {
            bad["nets"][port]["endpoints"].as_array_mut().unwrap().push(json!(format!("other.{port}")));
        }
        assert!(compile(&bad).is_err());
    }

    #[test]
    fn qspi_panel_requires_complete_physical_route() {
        let mut raw = json!({"schema_version":1,"id":"quad-display","name":"Quad display",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"lcd":{"model":"sc919","parameters":{}},
                "screen":{"model":"display-panel","parameters":{
                    "viewport":{"x":0,"y":0,"width":240,"height":320},"rotation_clockwise":90}},
                "light":{"model":"backlight","parameters":{"active_level":0}}},
            "nets":{},"links":[{"from":"lcd.pixels","to":"screen.pixels"},
                {"from":"light.brightness","to":"screen.brightness"}]});
        for (port, pad) in [
            ("SCK", 17),
            ("D0", 15),
            ("D1", 14),
            ("D2", 12),
            ("D3", 16),
            ("CS", 13),
            ("RESET", 10),
            ("TE", 18),
        ] {
            raw["nets"][port] =
                json!({"endpoints":[format!("chip.PA{pad}"),format!("lcd.{port}")]});
        }
        raw["nets"]["BL"] = json!({"endpoints":["chip.PA0","light.EN"]});
        for (model, width, height) in [("sc919", 240, 320), ("axs15231e", 180, 720)] {
            raw["devices"]["lcd"]["model"] = json!(model);
            raw["devices"]["screen"]["parameters"]["viewport"]["width"] = json!(width);
            raw["devices"]["screen"]["parameters"]["viewport"]["height"] = json!(height);
            for chip in ["ls2663", "ls2684"] {
                raw["chip"] = json!(chip);
                let board = compile(&raw).unwrap();
                assert_eq!(board["assembly"]["panel"]["model"], model);
                assert_eq!(board["screen"]["width"], height);
                assert_eq!(board["screen"]["height"], width);
                assert!(board["assembly"]["panel"]["pads"].get("DC").is_none());
            }
            for (path, value) in [
                ("/chip", json!("venusa")),
                ("/nets/D2/endpoints/0", json!("chip.PA19")),
                ("/nets/D2/endpoints", json!(["lcd.D2"])),
                ("/nets/D3/endpoints/1", json!("lcd.DC")),
                ("/devices/lcd/parameters", json!({"protocol":"st7789"})),
                ("/links", json!([])),
            ] {
                let mut invalid = raw.clone();
                *invalid.pointer_mut(path).unwrap() = value;
                assert!(compile(&invalid).is_err(), "accepted {path}");
            }
        }
        raw["devices"].as_object_mut().unwrap().remove("screen");
        raw["links"] = json!([]);
        assert!(compile(&raw).is_err());
    }

    #[test]
    fn trace_sources_follow_installed_board_wiring() {
        let mut raw = example();
        raw["nets"]["LCD_DC"]["endpoints"][0] = json!("chip.PA0");
        let rows = trace_sources(&compile(&raw).unwrap()).unwrap();
        let row = rows.as_array().unwrap().iter().find(|r| r["id"] == "chip.PA0").unwrap();
        assert_eq!(row["endpoint"], 0);
        assert!(row["nets"].as_array().unwrap().contains(&json!("LCD_DC")));
        assert!(row["connections"].as_array().unwrap().contains(&json!("lcd.DC")));
        assert!(!rows.as_array().unwrap().iter().any(|r| r["id"] == "chip.PB31"));
        let mini3: Value = serde_json::from_str(include_str!("../../../boards/arcs-mini3.json")).unwrap();
        let rows = trace_sources(&mini3).unwrap();
        let extio = rows.as_array().unwrap().iter().find(|r| r["id"] == "extio.PC3").unwrap();
        assert_eq!(extio["endpoint"], 83);
    }

    #[test]
    fn projection_follows_physical_nets() {
        let mut raw = example();
        raw["nets"]["LCD_DC"]["endpoints"][0] = json!("chip.PA0");
        raw["nets"]["POWER_KEY"]["endpoints"][0] = json!("chip.PB8");
        let board = compile(&raw).unwrap();
        assert_eq!(board["assembly"]["panel"]["pads"]["DC"], 0);
        assert_eq!(board["assembly"]["buttons"][0]["pad"], 40);
        assert_eq!(board["buttons"][0]["pin"], 8);
        assert_eq!(board["screen"]["width"], 240);
        assert_eq!(board["runtime"]["buttons"]["function"], "x-lisa-button-0");
        assert_eq!(
            crate::signals::physical(&board, &Value::Null).unwrap()["adc_uv"]["7"],
            1_680_000
        );
        assert_eq!(source(&board), &raw);
    }

    #[test]
    fn analog_pads_follow_chip_result_channels() {
        for chip in ["ls2663", "ls2684", "venusa"] {
            let routes: &[(u8, u8)] = if chip == "venusa" {
                &[(0, 2), (1, 3), (2, 4), (3, 5)]
            } else {
                &[(2, 4), (3, 5), (4, 6), (5, 7), (6, 8), (7, 9)]
            };
            for &(pin, channel) in routes {
                let raw = json!({"schema_version":1,"id":"analog","name":"Analog",
                    "chip":chip,"storage":{"flash_bytes":16777216},"devices":{},
                    "nets":{"VIN":{"endpoints":[format!("chip.PB{pin}")]}},"links":[],
                    "inputs":{"voltage":{"type":"voltage","net":"VIN","unit":"mV",
                        "range":{"min":0,"max":3300},"default":1680}}});
                let board = compile(&raw).unwrap();
                let physical = crate::signals::physical(&board, &Value::Null).unwrap();
                assert_eq!(physical["adc_uv"][channel.to_string()], 1_680_000);
                assert_eq!(physical["adc_uv"].as_object().unwrap().len(), 1);
            }
            if chip != "venusa" { assert!(adc_channel(chip, 33).is_err()); }
            assert!(adc_channel(chip, 40).is_err());
        }
        assert!(adc_channel("venusa", 39).is_err());
    }

    #[test]
    fn unknown_models_ports_and_duplicate_wires_are_errors() {
        let mut raw = example();
        raw["devices"]["lcd"]["model"] = json!("unknown-screen");
        assert!(
            compile(&raw)
                .unwrap_err()
                .to_string()
                .contains("Unsupported device model")
        );
        let mut raw = example();
        raw["nets"]["LCD_DC"]["endpoints"][1] = json!("lcd.UNKNOWN");
        assert!(compile(&raw).is_err());
        let mut raw = example();
        raw["nets"]["LCD_DC"]["endpoints"][0] = json!("chip.PA25");
        assert!(compile(&raw).is_err());
        let mut raw = example();
        raw["nets"]["LCD_DC"]["endpoints"][0] = json!("chip.PA31");
        assert!(compile(&raw).is_err());
        let mut raw = example();
        raw["devices"]["backlight"]["parameters"]["active_level"] = json!(2);
        assert!(compile(&raw).is_err());
    }

    #[test]
    fn invalid_large_viewport_is_rejected_without_arithmetic_overflow() {
        let mut raw = example();
        raw["devices"]["screen"]["parameters"]["viewport"]["x"] = json!(u32::MAX);
        assert!(compile(&raw).is_err());
    }

    #[test]
    fn st7789_optional_control_signals_preserve_required_data_nets() {
        let mut board = example();
        for signal in ["RESET", "TE"] {
            board["nets"].as_object_mut().unwrap().retain(|_, net|
                !net["endpoints"].as_array().unwrap().contains(&json!(format!("lcd.{signal}"))));
        }
        let plan = compile(&board).unwrap();
        assert!(plan["assembly"]["panel"]["pads"].get("RESET").is_none());
        assert!(plan["assembly"]["panel"]["pads"].get("TE").is_none());
        board["nets"].as_object_mut().unwrap().retain(|_, net|
            !net["endpoints"].as_array().unwrap().contains(&json!("lcd.DC")));
        assert!(compile(&board).is_err());
        for (pad, channel) in [(32, 2), (33, 3), (34, 4), (35, 5)] {
            assert_eq!(adc_channel("venusa", pad).unwrap(), channel);
        }
        assert!(adc_channel("venusa", 36).is_err());
    }

    #[test]
    fn amplifier_enable_requires_either_gpio_or_fixed_state() {
        let mut board: Value = serde_json::from_str(
            include_str!("../../../boards/venusa-rd-evb.json")).unwrap();
        board["devices"]["pa"]["parameters"] = json!({"fixed_enable":true});
        assert!(compile(&board).is_err());
        board["nets"].as_object_mut().unwrap().remove("PA_EN");
        for enabled in [true, false] {
            board["devices"]["pa"]["parameters"] = json!({"fixed_enable":enabled});
            let compiled = compile(&board).unwrap();
            assert_eq!(compiled["assembly"]["amplifier"], json!({"enabled":enabled}));
            assert_eq!(compiled["audio"], true);
        }
        board["devices"]["pa"]["parameters"] = json!({});
        assert!(compile(&board).is_err());
        board["devices"]["pa"]["parameters"] = json!({"fixed_enable":true,"active_level":1});
        assert!(compile(&board).is_err());
    }

    #[test]
    fn venusa_dvp_routes_preserve_receiver_bit_order() {
        let mut board: Value = serde_json::from_str(
            include_str!("../../../boards/venusa-rd-evb.json")).unwrap();
        for (port, pad) in [("MCLK", 17), ("PCLK", 10), ("HSYNC", 8),
                            ("VSYNC", 9), ("D0", 3), ("D1", 2), ("D2", 1), ("D3", 0)] {
            for net in board["nets"].as_object_mut().unwrap().values_mut() {
                if net["endpoints"].as_array().unwrap().contains(&json!(format!("camera.{port}"))) {
                    net["endpoints"][0] = json!(format!("chip.PA{pad}"));
                }
            }
        }
        // Remove the optional amplifier sharing the selected data input pad.
        board["devices"].as_object_mut().unwrap().remove("pa");
        board["nets"].as_object_mut().unwrap().retain(|_, net|
            !net["endpoints"].as_array().unwrap().contains(&json!("pa.IN")));
        assert_eq!(compile(&board).unwrap()["assembly"]["camera"]["pads"]["D0"], 3);
        for net in board["nets"].as_object_mut().unwrap().values_mut() {
            if net["endpoints"].as_array().unwrap().contains(&json!("camera.D0")) {
                net["endpoints"][0] = json!("chip.PA7");
            }
        }
        assert!(compile(&board).unwrap_err().to_string().contains("DVP pad route"));
    }

    #[test]
    fn venusa_memory_and_alternate_sccb_routes() {
        let mut board: Value = serde_json::from_str(
            include_str!("../../../boards/venusa-rd-evb.json")).unwrap();
        assert_eq!(compile(&board).unwrap()["assembly"]["psram_bytes"], 8 * 1024 * 1024);
        board["memory"] = json!({"psram_bytes":16 * 1024 * 1024});
        for net in board["nets"].as_object_mut().unwrap().values_mut() {
            if net["endpoints"].as_array().unwrap().contains(&json!("camera.SCL")) {
                net["endpoints"][0] = json!("chip.PB0");
            }
        }
        let plan = compile(&board).unwrap();
        assert_eq!(plan["assembly"]["psram_bytes"], 16 * 1024 * 1024);
        assert_eq!(plan["assembly"]["camera"]["pads"]["SCL"], 32);
        for size in [1, 4 * 1024 * 1024, 12 * 1024 * 1024, 32 * 1024 * 1024] {
            board["memory"]["psram_bytes"] = json!(size);
            assert!(compile(&board).is_err());
        }
        let mut arcs = example();
        arcs["memory"] = json!({"psram_bytes":16 * 1024 * 1024});
        assert!(compile(&arcs).is_err());
        assert!(i2c_routes().contains(&("venusa", 32, 33, 1)));
        assert!(i2c_routes().contains(&("venusa", 34, 35, 0)));
        assert!(!i2c_routes().iter().any(|(_, scl, sda, _)| scl == sda));
        assert_ne!(spi_routes("venusa")[0].0 & (1 << 10), 0);
        assert_ne!(spi_routes("venusa")[0].1 & (1 << 13), 0);
    }

    #[test]
    fn builtins_share_assembly_and_extio_ports_are_independent_of_soc() {
        for (raw, machine) in [
            (include_str!("../../../boards/arcs-mini2.json"), "arcs-board"),
            (
                include_str!("../../../boards/arcs-mini3.json"),
                "arcs-board",
            ),
            (include_str!("../../../boards/arcs-evb.json"), "arcs-board"),
            (
                include_str!("../../../boards/venusa-rd-evb.json"),
                "venusa-board",
            ),
        ] {
            let board = compile(&serde_json::from_str(raw).unwrap()).unwrap();
            assert_eq!(board["runtime"]["machine"], machine);
            assert!(board["definition"].is_object());
        }
        let venusa = compile(
            &serde_json::from_str(include_str!("../../../boards/venusa-rd-evb.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(venusa["camera"]["model"], "gc0328");
        assert_eq!(venusa["assembly"]["camera"]["pads"]["SCL"], 34);
        assert_eq!(venusa["assembly"]["camera"]["pads"]["SDA"], 33);
        assert_eq!(venusa["assembly"]["camera"]["pads"]["MCLK"], 35);
        assert_eq!(venusa["assembly"]["camera"]["pads"]["D7"], 31);
        let board = compile(
            &serde_json::from_str(include_str!("../../../boards/arcs-mini3.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(board["assembly"]["extio"]["address"], 108);
        assert_eq!(board["assembly"]["typec"]["address"], 49);
        assert_eq!(board["assembly"]["typec"]["usb_host"], true);
        assert_eq!(board["assembly"]["amplifier"]["pad"], 82);
        assert_eq!(board["assembly"]["camera"]["pads"]["PWDN"], 94);
        assert_eq!(board["assembly"]["sd"]["detect_endpoint"], 91);
        let mini: Value =
            serde_json::from_str(include_str!("../../../boards/arcs-mini2.json")).unwrap();
        assert_eq!(source(&board)["inputs"], mini["inputs"]);
        let mut conflicting = source(&board).clone();
        conflicting["devices"]["typec"]["parameters"]["address"] = json!(33);
        assert!(
            compile(&conflicting)
                .unwrap_err()
                .to_string()
                .contains("Duplicate I2C")
        );
    }

    #[test]
    fn serial_camera_assembly_validates_ports_and_routes() {
        let mut raw = json!({"schema_version":1,"id":"serial-camera","name":"Camera",
            "chip":"ls2684","storage":{"flash_bytes":16777216},
            "devices":{"sensor":{"model":"bf3901","parameters":{}}},"nets":{},"links":[]});
        for (port, pad) in [("SCL", "PB1"), ("SDA", "PB0"), ("MCLK", "PA26"),
                            ("PCLK", "PA25"), ("D0", "PA24"), ("VSYNC", "PA22")] {
            raw["nets"][port] = json!({"endpoints":[format!("chip.{pad}"),format!("sensor.{port}")]});
        }
        let compiled = compile(&raw).unwrap();
        assert_eq!(compiled["camera"]["model"], "bf3901");
        assert_eq!(compiled["assembly"]["camera"]["model"], "bf3901");
        assert_eq!(compiled["assembly"]["camera"]["pads"].as_object().unwrap().len(), 6);
        raw["nets"]["VSYNC"]["endpoints"][0] = json!("chip.PA3");
        assert!(compile(&raw).is_ok()); // A frame GPIO need not be a peripheral CS.
        raw["nets"]["D0"]["endpoints"][0] = json!("chip.PA27");
        assert!(compile(&raw).is_err());
        raw["nets"]["D0"]["endpoints"][0] = json!("chip.PA24");
        raw["nets"].as_object_mut().unwrap().remove("MCLK");
        assert!(compile(&raw).is_err());
    }

    #[test]
    fn imported_board_edits_preserve_storage_and_reject_live_changes() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("board.json");
        let mut raw = example();
        crate::storage::write_json(&path, &raw).unwrap();
        let mut catalog =
            crate::catalog::Catalog::open(&root, &temp.path().join("library")).unwrap();
        catalog.import_board(&path).unwrap();
        let item = catalog.create("mini-custom", None, Some("custom")).unwrap();
        let instance = Path::new(item["path"].as_str().unwrap());
        let flash = crate::storage::sha256(&instance.join("flash.bin")).unwrap();
        let otp = crate::storage::sha256(&instance.join("otp.bin")).unwrap();
        let uid = item["uid"].clone();
        raw["nets"]["LCD_DC"]["endpoints"][0] = json!("chip.PA0");
        crate::storage::write_json(&path, &raw).unwrap();
        let lease =
            crate::storage::locked(instance, &catalog.layout("mini-custom").unwrap()).unwrap();
        assert!(catalog.import_board(&path).is_err());
        drop(lease);
        catalog.import_board(&path).unwrap();
        let next = catalog.device(item["id"].as_str().unwrap()).unwrap();
        assert_eq!(
            next["hardware"]["board"]["assembly"]["panel"]["pads"]["DC"],
            0
        );
        assert_eq!(next["uid"], uid);
        assert_eq!(
            crate::storage::sha256(&instance.join("flash.bin")).unwrap(),
            flash
        );
        assert_eq!(
            crate::storage::sha256(&instance.join("otp.bin")).unwrap(),
            otp
        );
        raw["storage"]["flash_bytes"] = json!(8 * 1024 * 1024);
        crate::storage::write_json(&path, &raw).unwrap();
        assert!(catalog.import_board(&path).is_err());
    }

    #[test]
    fn invalid_reload_retains_the_last_complete_hardware_catalog() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let temp = tempfile::tempdir().unwrap();
        let mut catalog = crate::catalog::Catalog::open(&root, temp.path()).unwrap();
        let before = (catalog.boards.clone(), catalog.chips.clone());
        let custom = temp.path().join("boards/broken.json");
        std::fs::create_dir_all(custom.parent().unwrap()).unwrap();
        crate::storage::write_json(&custom, &json!({"schema_version":1,"id":"broken"})).unwrap();
        assert!(catalog.reload_hardware().is_err());
        assert_eq!((catalog.boards.clone(), catalog.chips.clone()), before);
        std::fs::remove_file(custom).unwrap();
        catalog.reload_hardware().unwrap();
    }

    use std::path::Path;

    #[test]
    fn modem_routes_reserve_the_uart_and_reject_unsupported_wiring() {
        let mut raw = json!({"schema_version":1,"id":"modem-test","name":"Modem",
            "chip":"ls2684","storage":{"flash_bytes":16777216},"devices":{},"nets":{}});
        raw["devices"]["cellular"] = json!({"model":"ml307c-gc-cn"});
        raw["nets"]["MODEM_TX"] = json!({"endpoints":["cellular.TX","chip.PA8"]});
        raw["nets"]["MODEM_RX"] = json!({"endpoints":["cellular.RX","chip.PA9"]});
        let compiled = compile(&raw).unwrap();
        assert_eq!(compiled["uart_channels"], json!([0, 1]));
        assert_eq!(compiled["assembly"]["modem"], json!({"id":"cellular","model":"ml307c-gc-cn","TX":8,"RX":9}));
        let mut duplicate = raw.clone();
        duplicate["devices"]["other"] = json!({"model":"ml307c-gc-cn"});
        duplicate["nets"]["OTHER_TX"] = json!({"endpoints":["other.TX","chip.PB7"]});
        duplicate["nets"]["OTHER_RX"] = json!({"endpoints":["other.RX","chip.PB6"]});
        assert!(compile(&duplicate).is_err());
        let mut shared = raw.clone();
        shared["devices"]["probe"] = json!({"model":"signal-probe","parameters":{"active_level":1}});
        shared["nets"]["MODEM_RX"]["endpoints"].as_array_mut().unwrap().push(json!("probe.IN"));
        assert!(compile(&shared).unwrap_err().to_string().contains("point-to-point"));
        for (path, value) in [
            ("/nets/MODEM_RX/endpoints/1", json!("chip.PA10")),
            ("/nets/MODEM_TX/endpoints/1", json!("chip.PA9")),
            ("/chip", json!("venusa")),
            ("/devices/cellular/model", json!("listenai-at-modem")),
            ("/devices/cellular/model", json!("ec801e")),
            ("/devices/cellular", json!({"model":"ml307c-gc-cn","parameters":{"baud":921600}})),
        ] {
            let mut bad = raw.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(compile(&bad).is_err(), "accepted {path}");
        }
    }

    #[test]
    fn nor_capacity_is_declared_per_device() {
        let raw = json!({"schema_version":1,"id":"unequal-nor","name":"Unequal NOR",
            "chip":"ls2684", "devices":{
                "boot":{"model":"spi-nor","parameters":{"capacity_bytes":4194304,"chip_select":0}},
                "data":{"model":"spi-nor","parameters":{"capacity_bytes":8388608,"chip_select":1}}},
            "nets":{"CS":{"endpoints":["chip.PA11","data.CS"]}},
            "links":[{"from":"chip.flash.data","to":"boot.bus"},
                     {"from":"chip.flash.data","to":"data.bus"}]});
        let compiled = compile(&raw).unwrap();
        assert_eq!(compiled["flash_bytes"],12582912);
        assert_eq!(compiled["flash_devices"][0]["capacity_bytes"],4194304);
        assert_eq!(compiled["flash_devices"][1]["file"],"flash-cs1.bin");
        assert_eq!(compiled["assembly"]["nor"][1]["capacity_bytes"],8388608);
        for (path,value) in [
            ("/devices/data/parameters/capacity_bytes",json!(0)),
            ("/devices/data/parameters/capacity_bytes",json!(6291456)),
            ("/devices/data/parameters/capacity_bytes",json!(33554432)),
            ("/devices/data/parameters/chip_select",json!(0)),
            ("/devices/data/parameters/chip_select",json!(2)),
            ("/chip",json!("venusa")),
        ] {
            let mut bad = raw.clone(); *bad.pointer_mut(path).unwrap() = value;
            assert!(compile(&bad).is_err(), "accepted {path}");
        }
    }
}
