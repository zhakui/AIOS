//! Borrowed, independently callable platform services and durable Run handles.
use crate::{request_key, Client, Error};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

pub struct Run<'a> { client: &'a Client, pub id: String }
impl<'a> Run<'a> {
    fn from_value(client: &'a Client, value: Value) -> Result<Self, Error> {
        let id = value["id"].as_str().ok_or_else(|| Error::new("PROTOCOL_ERROR", "run ID missing"))?.to_owned();
        Ok(Self { client, id })
    }
    fn start(client: &'a Client, method: &str, mut params: Value) -> Result<Self, Error> {
        let object = params.as_object_mut().ok_or_else(|| Error::new("INVALID_ARGUMENT", "params must be an object"))?;
        object.entry("idempotency_key".to_string()).or_insert_with(|| Value::String(request_key()));
        Self::from_value(client, client.call(method, params)?)
    }
    pub fn get(&self) -> Result<Value, Error> { self.client.call("run.get", json!({"run_id": self.id})) }
    pub fn cancel(&self) -> Result<Value, Error> { self.client.call("run.cancel", json!({"run_id": self.id})) }
    pub fn pause(&self) -> Result<Value, Error> { self.client.call("run.pause", json!({"run_id": self.id})) }
    pub fn resume(&self) -> Result<Value, Error> { self.client.call("run.resume", json!({"run_id": self.id})) }
    pub fn events(&self, cursor: u64) -> Result<Value, Error> { self.client.call("run.events", json!({"run_id": self.id, "cursor": cursor})) }
    pub fn wait(&self, timeout: Duration) -> Result<Value, Error> {
        let deadline = Instant::now() + timeout;
        loop {
            let value = self.get()?;
            match value["state"].as_str() {
                Some("succeeded") => {
                    if value["redacted"] == true { return Err(Error::new("SOURCE_REVOKED", "run result no longer authorized")); }
                    return Ok(value["result"].clone());
                },
                Some("failed" | "cancelled" | "timed_out" | "interrupted") => {
                    return Err(serde_json::from_value(value["error"].clone()).unwrap_or_else(|_| Error::new("RUN_ENDED", "run did not succeed")));
                },
                _ => {}
            }
            if Instant::now() >= deadline { return Err(Error::new("WAIT_TIMEOUT", "explicitly cancel to stop server execution")); }
            std::thread::sleep(Duration::from_millis(30));
        }
    }
}

macro_rules! service {
    ($name:ident, $namespace:literal, {$($sync:ident => $sm:literal),*}, {$($start:ident => $am:literal),*}) => {
        pub struct $name<'a>(pub(crate) &'a Client);
        impl<'a> $name<'a> {
            pub fn call(&self, action: &str, params: Value) -> Result<Value, Error> { self.0.call(&format!("{}.{}", $namespace, action), params) }
            $(pub fn $sync(&self, params: Value) -> Result<Value, Error> { self.0.call(concat!($namespace, ".", $sm), params) })*
            $(pub fn $start(&self, params: Value) -> Result<Run<'a>, Error> { Run::start(self.0, concat!($namespace, ".", $am), params) })*
        }
    }
}
service!(Memory, "memory", {remember=>"remember", get=>"get", query=>"query", share=>"share", forget=>"forget"}, {extract=>"extract"});
service!(Knowledge, "knowledge", {create_collection=>"collection.create", collections=>"collection.list", share=>"collection.share", document=>"document.get", delete=>"document.delete"}, {ingest=>"ingest", index=>"index_document", retrieve=>"retrieve"});
service!(Rag, "rag", {}, {retrieve=>"retrieve", answer=>"answer"});
service!(Tools, "tool", {register=>"register", list=>"list", get=>"get", share=>"share", revoke=>"revoke"}, {invoke=>"invoke", import_mcp=>"import_mcp"});
service!(Skills, "skill", {register=>"register", list=>"list", get=>"get", catalog=>"catalog", share=>"share", revoke=>"revoke"}, {execute=>"execute"});
service!(Agents, "agent", {register=>"register", list=>"list", get=>"get", share=>"share", revoke=>"revoke"}, {run=>"run"});
service!(Teams, "team", {register=>"register", list=>"list", get=>"get", share=>"share", revoke=>"revoke", send=>"send", messages=>"messages"}, {run=>"run"});
service!(Workflows, "workflow", {register=>"register", list=>"list", get=>"definition", share=>"share", revoke=>"revoke"}, {run=>"run"});
service!(Orchestrators, "orchestrator", {}, {run=>"run"});
service!(Sessions, "session", {create=>"create", list=>"list", get=>"get", attach=>"attach", detach=>"detach", compact=>"compact", fork=>"fork", suspend=>"suspend", resume=>"resume", close=>"close"}, {});
service!(Mcp, "mcp", {servers=>"servers", close=>"close"}, {discover=>"discover", request=>"request"});
service!(Context, "context", {build=>"build"}, {});
service!(Evaluation, "evaluation", {result=>"result", trend=>"trend", compare=>"compare"}, {run=>"run"});
service!(Runs, "run", {get=>"get", list=>"list", events=>"events", trace=>"trace", signal=>"signal", artifacts=>"artifacts", replay=>"replay", forget=>"forget"}, {});
impl<'a> Runs<'a> {
    pub fn submit(&self, kind: &str, mut request: Value) -> Result<Run<'a>, Error> {
        request.as_object_mut().ok_or_else(|| Error::new("INVALID_ARGUMENT", "request must be object"))?
            .entry("idempotency_key".to_string()).or_insert_with(|| Value::String(request_key()));
        Run::from_value(self.0, self.0.call("run.submit", json!({"kind": kind, "request": request}))?)
    }
}

// Added after the Tool/Callable split. `Tool` remains the transitional alias of `Callable`
// so code written against either keeps working (contracts/00-glossary.md).
service!(Callables, "callable", {register=>"register", list=>"list", get=>"get", share=>"share", revoke=>"revoke"}, {invoke=>"invoke", import_mcp=>"import_mcp"});
service!(Artifacts, "artifact", {get=>"get"}, {});
service!(Media, "media", {get=>"get", list=>"list", delete=>"delete"}, {put=>"put"});
service!(Datasets, "dataset", {register=>"register", list=>"list", get=>"get", share=>"share", revoke=>"revoke"}, {});
service!(Schedules, "schedule", {list=>"list", get=>"get", delete=>"delete"}, {create=>"create", update=>"update"});
service!(Learning, "learning", {preferences=>"preferences", hint=>"hint", forget=>"forget"}, {});
service!(Networks, "network", {status=>"status", get=>"get", cancel=>"cancel", forget=>"forget", link=>"link", link_subscribe=>"link.subscribe", link_unsubscribe=>"link.unsubscribe"}, {request=>"request"});
service!(Vehicles, "vehicle", {subscribe=>"subscribe", unsubscribe=>"unsubscribe", climate_submit=>"climate.submit", command_get=>"command.get", vss_map=>"vss_map", read=>"read", write=>"write"}, {});
service!(Audio, "audio", {recognize=>"recognize", speak=>"speak", capture=>"capture", play_media=>"play_media", recorder_start=>"recorder.start", recorder_stop=>"recorder.stop", player_open=>"player.open", player_play=>"player.play", player_pause=>"player.pause", player_stop=>"player.stop", player_seek=>"player.seek", player_volume=>"player.volume", player_close=>"player.close"}, {});
service!(Cameras, "camera", {analyze=>"analyze", capture=>"capture", stream_start=>"stream.start", stream_stop=>"stream.stop"}, {});
service!(Hardware, "hardware", {capabilities=>"capabilities"}, {});
service!(Gnss, "gnss", {get=>"get", subscribe=>"subscribe", unsubscribe=>"unsubscribe"}, {});
service!(Map, "map", {route=>"route", search=>"search", geocode=>"geocode", reverse_geocode=>"reverse_geocode"}, {});
service!(Motion, "motion", {snapshot=>"snapshot", subscribe=>"subscribe", unsubscribe=>"unsubscribe"}, {});
service!(Streams, "stream", {stats=>"stats"}, {});
service!(Resources, "resource", {acquire=>"acquire", renew=>"renew", release=>"release"}, {});
service!(Objects, "object", {search=>"search", derive=>"derive", vector_search=>"vector_search"}, {index=>"index"});
// `generate` is synchronous now; only `embed` still returns a Run.
service!(Ai, "ai", {generate=>"generate"}, {embed=>"embed"});
service!(Tasks, "task", {get=>"get", cancel=>"cancel", forget=>"forget"}, {});
service!(Storage, "storage", {}, {put=>"put", get=>"get", delete=>"delete"});
service!(Events, "events", {poll=>"poll"}, {});
