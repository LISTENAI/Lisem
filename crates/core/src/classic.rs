//! Run-bound virtual classic Bluetooth peer. Pairing keys belong to the peer, never the guest.
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use uuid::Uuid;

pub struct Gateway {
    path: PathBuf,
    owner: Option<String>,
    connection: Option<String>,
    generation: Option<u64>,
    saved_generation: Option<u64>,
    settings: Value,
    status: Value,
    ended: bool,
}

fn address(value: &str) -> Result<String> {
    ensure!(
        value.len() == 17,
        "Expected Bluetooth address XX:XX:XX:XX:XX:XX"
    );
    let bytes: Vec<u8> = value
        .split(':')
        .map(|part| {
            ensure!(part.len() == 2, "Invalid Bluetooth address");
            Ok(u8::from_str_radix(part, 16).context("Invalid Bluetooth address")?)
        })
        .collect::<Result<_>>()?;
    ensure!(bytes.len() == 6, "Invalid Bluetooth address");
    Ok(bytes.iter().rev().map(|v| format!("{v:02x}")).collect())
}

impl Gateway {
    pub fn new(instance: &Path) -> Self {
        Self {
            path: instance.join("classic-bluetooth.json"),
            owner: None,
            connection: None,
            generation: None,
            saved_generation: None,
            settings: Value::Null,
            status: json!({"active":false}),
            ended: false,
        }
    }

    pub fn ended(&mut self) {
        self.ended = true;
        self.status["active"] = json!(false);
        self.status["error"] = json!("Instance stopped");
    }

    fn result(&self) -> Value {
        let mut status = self.status.clone();
        status.as_object_mut().unwrap().remove("generation");
        status["peer"] = json!(self.owner);
        status["connection"] = json!(self.connection);
        status["local_address"] = self.settings["local_address"].clone();
        status
    }

    pub fn active(&self) -> bool {
        self.owner.is_some() && !self.ended
    }

    pub fn poll(&mut self, mut exchange: impl FnMut(&Value) -> Result<Value>) -> Result<()> {
        if !self.active() {
            return Ok(());
        }
        self.status = exchange(&json!({"action":"status"}))?;
        if self.generation.is_some() && self.generation != self.status["generation"].as_u64() {
            self.connection = None;
        }
        if self.status["encrypted"] == true
            && self.status["authenticated"] == true
            && self.status["bonded"] == true
            && self.saved_generation != self.status["generation"].as_u64()
        {
            let bond = exchange(&json!({"action":"bond_export"}))?;
            ensure!(bond.is_object(), "Missing authenticated Bluetooth bond");
            self.settings["bond"] = bond;
            // NamedTempFile + atomic replacement keeps Unix permissions at 0600.
            crate::storage::write_json(&self.path, &self.settings)?;
            self.saved_generation = self.status["generation"].as_u64();
        }
        Ok(())
    }

    pub fn call(
        &mut self,
        request: &Value,
        mut exchange: impl FnMut(&Value) -> Result<Value>,
    ) -> Result<Value> {
        let action = request["action"]
            .as_str()
            .context("Missing classic Bluetooth action")?;
        if action == "capabilities" {
            return Ok(
                json!({"profiles":["hfp_ag","a2dp_sink"],"connections":1,"bond_slots":1,
                "pairing":["ssp_just_works"],"codecs":["cvsd","msbc"],
                "pcm":{"format":"s16le","channels":1,"rates":[8000,16000]},
                "max_write_samples":384,"max_read_frames":8,
                "a2dp":{"codecs":["sbc"],"rates":[16000,32000,44100,48000],"channels":[1,2]},
                "avrcp":{"buttons":["play","pause","stop","next","previous"],"volume_max":127}}),
            );
        }
        if action == "open" {
            ensure!(!self.ended, "Instance stopped");
            ensure!(
                self.owner.is_none(),
                "Classic Bluetooth peer is already owned"
            );
            self.settings = if self.path.exists() {
                crate::storage::read_json(&self.path)?
            } else {
                let id = Uuid::new_v4();
                let mut bytes = id.as_bytes()[..6].to_vec();
                bytes[0] = (bytes[0] & 0xfc) | 2;
                let local = bytes
                    .iter()
                    .map(|v| format!("{v:02X}"))
                    .collect::<Vec<_>>()
                    .join(":");
                json!({"version":1,"local_address":local,"bond":null})
            };
            ensure!(
                self.settings["version"] == 1,
                "Unsupported classic Bluetooth storage version"
            );
            address(
                self.settings["local_address"]
                    .as_str()
                    .context("Missing Bluetooth peer address")?,
            )?;
            if let Some(bond) = self.settings["bond"].as_object() {
                let mut restore = Value::Object(bond.clone());
                restore["action"] = json!("bond_import");
                exchange(&restore)?;
            }
            crate::storage::write_json(&self.path, &self.settings)?;
            let status = exchange(&json!({"action":"status"}))?;
            ensure!(status.is_object(), "Invalid classic Bluetooth status");
            ensure!(
                status["active"] != true,
                "Classic Bluetooth connection is already active"
            );
            self.status = status;
            self.owner = Some(Uuid::new_v4().to_string());
            return Ok(self.result());
        }
        ensure!(
            self.owner.is_some() && request["peer"].as_str() == self.owner.as_deref(),
            "Stale classic Bluetooth peer"
        );
        if action == "status" {
            self.poll(&mut exchange)?;
            return Ok(self.result());
        }
        if action == "close" {
            self.poll(&mut exchange)?;
            if !self.ended && self.status["active"] == true {
                ensure!(
                    self.generation == self.status["generation"].as_u64(),
                    "Stale classic Bluetooth connection"
                );
                self.status = exchange(&json!({"action":"cancel","generation":self.generation}))?;
                ensure!(
                    self.status["active"] == false,
                    "Bluetooth cancellation was not confirmed"
                );
            }
            self.owner = None;
            self.connection = None;
            self.generation = None;
            self.status = json!({"active":false});
            return Ok(self.result());
        }
        ensure!(!self.ended, "Instance stopped");
        self.poll(&mut exchange)?;
        if action == "connect" || action == "listen" {
            ensure!(
                self.status["active"] != true,
                "Classic Bluetooth connection is active"
            );
            let local = address(self.settings["local_address"].as_str().unwrap())?;
            let mut native = json!({"action":action,"local_address":local});
            if action == "connect" {
                native["address"] = json!(address(
                    request["address"]
                        .as_str()
                        .context("Missing Bluetooth address")?
                )?);
            }
            self.status = exchange(&native)?;
            self.generation = Some(
                self.status["generation"]
                    .as_u64()
                    .context("Missing BR generation")?,
            );
            self.connection = Some(Uuid::new_v4().to_string());
            return Ok(self.result());
        }
        if action == "forget" {
            ensure!(
                self.status["active"] != true,
                "Disconnect before forgetting the Bluetooth bond"
            );
            self.status = exchange(&json!({"action":"forget"}))?;
            self.settings["bond"] = Value::Null;
            self.saved_generation = None;
            crate::storage::write_json(&self.path, &self.settings)?;
            return Ok(self.result());
        }
        ensure!(
            self.connection.is_some()
                && request["connection"].as_str() == self.connection.as_deref()
                && self.generation == self.status["generation"].as_u64(),
            "Stale classic Bluetooth connection"
        );
        let mut native = json!({"action":action,"generation":self.generation});
        for key in match action {
            "disconnect" | "cancel" | "audio_read" | "audio_start" | "audio_stop"
            | "media_read" => &[][..],
            "audio_write" => &["pcm"][..],
            "audio_record" | "media_record" => &["enabled"][..],
            "remote_button" => &["key", "pressed"][..],
            "remote_volume" => &["value"][..],
            "call" => &["state"][..],
            "gain" => &["target", "value"][..],
            _ => bail!("Unknown classic Bluetooth action"),
        } {
            native[key] = request[key].clone();
        }
        let value = exchange(&native)?;
        if action == "audio_read" || action == "media_read" {
            return Ok(json!({"frames":value}));
        }
        self.status = value;
        self.poll(exchange)?;
        Ok(self.result())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    struct Peer {
        state: Value,
        requests: Vec<Value>,
        bond: Value,
    }
    impl Peer {
        fn new() -> Self {
            Self {
                state: json!({"active":false,"generation":0}),
                requests: vec![],
                bond: json!({"version":1,"data":"private-key-material"}),
            }
        }
        fn call(&mut self, p: &Value) -> Result<Value> {
            self.requests.push(p.clone());
            match p["action"].as_str().unwrap() {
                "connect" | "listen" => {
                    self.state = json!({"active":true,"generation":self.state["generation"].as_u64().unwrap()+1});
                }
                "cancel" => {
                    ensure!(
                        p["generation"] == self.state["generation"],
                        "bad native generation"
                    );
                    self.state["active"] = json!(false);
                }
                "bond_export" => return Ok(self.bond.clone()),
                "bond_import" => {
                    ensure!(p["data"] == self.bond["data"], "bad saved bond");
                }
                "status" => (),
                _ => bail!("Unexpected native action"),
            }
            Ok(self.state.clone())
        }
    }

    #[test]
    fn listening_owns_a_generation_without_assuming_a_remote_address() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let native = RefCell::new(Peer::new());
        let mut exchange = |p: &Value| native.borrow_mut().call(p);
        let mut gateway = Gateway::new(dir.path());
        let opened = gateway.call(&json!({"action":"open"}), &mut exchange)?;
        let peer = opened["peer"].clone();
        let listening = gateway.call(&json!({"action":"listen","peer":peer}), &mut exchange)?;
        let request = native
            .borrow()
            .requests
            .iter()
            .find(|p| p["action"] == "listen")
            .unwrap()
            .clone();
        assert!(request.get("address").is_none());
        assert!(request["local_address"].is_string());
        assert!(listening["connection"].is_string());
        assert!(
            gateway
                .call(&json!({"action":"listen","peer":peer}), &mut exchange)
                .is_err()
        );
        assert!(
            gateway
                .call(
                    &json!({"action":"media_read","peer":peer,"connection":"old"}),
                    &mut exchange
                )
                .is_err()
        );
        gateway.call(&json!({"action":"close","peer":peer}), &mut exchange)?;
        assert_eq!(native.borrow().state["active"], false);
        Ok(())
    }

    #[test]
    fn failed_open_does_not_reserve_an_unreturned_owner() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let mut gateway = Gateway::new(dir.path());
        assert!(
            gateway
                .call(&json!({"action":"open"}), |_| bail!("Transport failed"))
                .is_err()
        );
        assert!(!gateway.active());
        let native = RefCell::new(Peer::new());
        let result = gateway.call(&json!({"action":"open"}), |p| native.borrow_mut().call(p))?;
        assert!(result["peer"].is_string());
        Ok(())
    }

    #[test]
    fn persists_only_authenticated_bond_and_never_returns_key() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let native = RefCell::new(Peer::new());
        let mut exchange = |p: &Value| native.borrow_mut().call(p);
        let mut gateway = Gateway::new(dir.path());
        let opened = gateway.call(&json!({"action":"open"}), &mut exchange)?;
        let peer = opened["peer"].clone();
        assert!(
            gateway
                .call(
                    &json!({"action":"connect","peer":"other","address":"12:34:56:78:90:AB"}),
                    &mut exchange
                )
                .is_err()
        );
        let connected = gateway.call(
            &json!({"action":"connect","peer":peer,"address":"12:34:56:78:90:AB"}),
            &mut exchange,
        )?;
        let wire = native
            .borrow()
            .requests
            .iter()
            .find(|p| p["action"] == "connect")
            .unwrap()
            .clone();
        assert_eq!(wire["address"], "ab9078563412");
        native.borrow_mut().state["bonded"] = json!(true);
        gateway.poll(&mut exchange)?;
        assert!(crate::storage::read_json(&gateway.path)?["bond"].is_null());
        native.borrow_mut().state["encrypted"] = json!(true);
        gateway.poll(&mut exchange)?;
        assert!(crate::storage::read_json(&gateway.path)?["bond"].is_null());
        native.borrow_mut().state["authenticated"] = json!(true);
        gateway.poll(&mut exchange)?;
        assert_eq!(
            crate::storage::read_json(&gateway.path)?["bond"],
            native.borrow().bond
        );
        let status = gateway.call(&json!({"action":"status","peer":peer}), &mut exchange)?;
        assert!(!status.to_string().contains("private-key-material"));
        assert_eq!(status["connection"], connected["connection"]);
        assert!(gateway.call(&json!({"action":"bond_export","peer":peer,"connection":connected["connection"]}), &mut exchange).is_err());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                std::fs::metadata(&gateway.path)?.permissions().mode() & 0o777,
                0o600
            );
        }
        gateway.call(&json!({"action":"close","peer":peer}), &mut exchange)?;
        let mut next = Gateway::new(dir.path());
        let reopened = next.call(&json!({"action":"open"}), &mut exchange)?;
        assert_eq!(reopened["local_address"], opened["local_address"]);
        assert_ne!(reopened["peer"], opened["peer"]);
        assert!(
            native
                .borrow()
                .requests
                .iter()
                .any(|p| p["action"] == "bond_import")
        );
        Ok(())
    }

    #[test]
    fn reset_and_end_cannot_operate_or_cancel_new_connection() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let native = RefCell::new(Peer::new());
        let mut exchange = |p: &Value| native.borrow_mut().call(p);
        let mut gateway = Gateway::new(dir.path());
        let opened = gateway.call(&json!({"action":"open"}), &mut exchange)?;
        let peer = opened["peer"].clone();
        let connected = gateway.call(
            &json!({"action":"connect","peer":peer,"address":"12:34:56:78:90:AB"}),
            &mut exchange,
        )?;
        native.borrow_mut().state["generation"] = json!(2);
        let request = json!({"action":"audio_record","peer":peer,"connection":connected["connection"],"enabled":true});
        assert!(gateway.call(&request, &mut exchange).is_err());
        assert!(
            gateway
                .call(&json!({"action":"close","peer":peer}), &mut exchange)
                .is_err()
        );
        assert!(
            !native
                .borrow()
                .requests
                .iter()
                .any(|p| p["action"] == "cancel")
        );
        // Reset has ended the old link: ownership can now be released without a stale cancellation.
        native.borrow_mut().state["active"] = json!(false);
        gateway.call(&json!({"action":"close","peer":peer}), &mut exchange)?;
        gateway.ended();
        assert!(
            gateway
                .call(&json!({"action":"open"}), &mut exchange)
                .is_err()
        );
        Ok(())
    }
}
