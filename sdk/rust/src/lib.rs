//! Synchronous AIOS API v1 client. Invoke outside latency-sensitive UI/audio threads.
pub mod ffi;
pub mod services;

use reqwest::blocking::Client as HttpClient;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::Read;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

static SEQUENCE: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Error {
    pub code: String,
    pub message: String,
    #[serde(default)]
    pub details: Value,
}

impl Error {
    pub(crate) fn new(code: &str, message: impl ToString) -> Self {
        Self { code: code.into(), message: message.to_string(), details: Value::Null }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}
impl std::error::Error for Error {}

pub struct Client {
    http: HttpClient,
    endpoint: String,
    token: String,
}

impl Client {
    pub fn memory(&self) -> services::Memory<'_> { services::Memory(self) }
    pub fn knowledge(&self) -> services::Knowledge<'_> { services::Knowledge(self) }
    pub fn rag(&self) -> services::Rag<'_> { services::Rag(self) }
    pub fn tools(&self) -> services::Tools<'_> { services::Tools(self) }
    pub fn skills(&self) -> services::Skills<'_> { services::Skills(self) }
    pub fn agents(&self) -> services::Agents<'_> { services::Agents(self) }
    pub fn teams(&self) -> services::Teams<'_> { services::Teams(self) }
    pub fn workflows(&self) -> services::Workflows<'_> { services::Workflows(self) }
    pub fn orchestrators(&self) -> services::Orchestrators<'_> { services::Orchestrators(self) }
    pub fn sessions(&self) -> services::Sessions<'_> { services::Sessions(self) }
    pub fn runs(&self) -> services::Runs<'_> { services::Runs(self) }
    pub fn mcp(&self) -> services::Mcp<'_> { services::Mcp(self) }
    pub fn context(&self) -> services::Context<'_> { services::Context(self) }
    pub fn evaluation(&self) -> services::Evaluation<'_> { services::Evaluation(self) }
    pub fn callables(&self) -> services::Callables<'_> { services::Callables(self) }
    pub fn artifacts(&self) -> services::Artifacts<'_> { services::Artifacts(self) }
    pub fn media(&self) -> services::Media<'_> { services::Media(self) }
    pub fn datasets(&self) -> services::Datasets<'_> { services::Datasets(self) }
    pub fn schedules(&self) -> services::Schedules<'_> { services::Schedules(self) }
    pub fn learning(&self) -> services::Learning<'_> { services::Learning(self) }
    pub fn network(&self) -> services::Networks<'_> { services::Networks(self) }
    pub fn objects(&self) -> services::Objects<'_> { services::Objects(self) }
    pub fn ai(&self) -> services::Ai<'_> { services::Ai(self) }
    pub fn storage(&self) -> services::Storage<'_> { services::Storage(self) }
    pub fn tasks(&self) -> services::Tasks<'_> { services::Tasks(self) }
    pub fn events(&self) -> services::Events<'_> { services::Events(self) }
    pub fn audio(&self) -> services::Audio<'_> { services::Audio(self) }
    pub fn camera(&self) -> services::Cameras<'_> { services::Cameras(self) }
    pub fn resources(&self) -> services::Resources<'_> { services::Resources(self) }
    pub fn vehicles(&self) -> services::Vehicles<'_> { services::Vehicles(self) }
    pub fn new(endpoint: &str, token: &str) -> Result<Self, Error> {
        let url = reqwest::Url::parse(endpoint).map_err(|_| Error::new("INVALID_ARGUMENT", "invalid endpoint"))?;
        if !matches!(url.scheme(), "http" | "https") || url.host_str().is_none()
            || !url.username().is_empty() || url.password().is_some() || token.is_empty()
            || token.contains(['\r', '\n']) || url.query().is_some() || url.fragment().is_some() {
            return Err(Error::new("INVALID_ARGUMENT", "invalid endpoint or credential"));
        }
        let http = HttpClient::builder().timeout(Duration::from_secs(10))
            .redirect(reqwest::redirect::Policy::none()).build()
            .map_err(|_| Error::new("TRANSPORT_ERROR", "cannot initialize HTTP client"))?;
        Ok(Self { http, endpoint: format!("{}/v1/rpc", endpoint.trim_end_matches('/')), token: token.into() })
    }

    pub fn call(&self, method: &str, params: Value) -> Result<Value, Error> {
        if !params.is_object() {
            return Err(Error::new("INVALID_ARGUMENT", "params must be an object"));
        }
        let id = format!("rust-{}-{}", std::process::id(), SEQUENCE.fetch_add(1, Ordering::Relaxed));
        let response = self.http.post(&self.endpoint).bearer_auth(&self.token)
            .json(&json!({"id": id, "api_version": "1", "method": method, "params": params}))
            .send().map_err(|_| Error::new("TRANSPORT_ERROR", "AIOS request failed"))?;
        let mut bytes = Vec::new();
        response.take(4_194_305).read_to_end(&mut bytes)
            .map_err(|_| Error::new("TRANSPORT_ERROR", "cannot read response"))?;
        if bytes.len() > 4_194_304 {
            return Err(Error::new("PROTOCOL_ERROR", "response too large"));
        }
        let envelope: Value = serde_json::from_slice(&bytes)
            .map_err(|_| Error::new("PROTOCOL_ERROR", "invalid response JSON"))?;
        if envelope["id"] != id || envelope["api_version"] != "1" {
            return Err(Error::new("PROTOCOL_ERROR", "response identity/version mismatch"));
        }
        if let Some(error) = envelope.get("error") {
            return Err(serde_json::from_value(error.clone())
                .unwrap_or_else(|_| Error::new("PROTOCOL_ERROR", "invalid error envelope")));
        }
        envelope.get("result").cloned().ok_or_else(|| Error::new("PROTOCOL_ERROR", "missing result"))
    }

    pub fn transition(&self, state: &str) -> Result<Value, Error> {
        self.call("app.transition", json!({"state": state}))
    }

    pub fn vehicle_read(&self, signal: &str) -> Result<Value, Error> {
        self.call("vehicle.read", json!({"signal": signal}))
    }

    /// One synchronous OpenAI-compatible chat completion.
    ///
    /// `request` is the OpenAI request body: `{"messages": [...], "model": ...}` plus
    /// the chat options (`temperature`, `tools`, `response_format`, ...). The response
    /// is `chat.completion`, not a task. An absent `idempotency_key` is filled with a
    /// fresh one so a retried HTTP call reuses the same task instead of billing twice.
    pub fn generate(&self, mut request: Value) -> Result<Value, Error> {
        request.as_object_mut()
            .ok_or_else(|| Error::new("INVALID_ARGUMENT", "request must be an object"))?
            .entry("idempotency_key".to_string())
            .or_insert_with(|| Value::String(request_key()));
        self.call("ai.generate", request)
    }

    pub fn acquire(&self, resource: &str, ttl_ms: u32) -> Result<Value, Error> {
        self.call("resource.acquire", json!({"resource": resource, "ttl_ms": ttl_ms}))
    }

    pub fn task(&self, task_id: &str) -> Result<Value, Error> {
        self.call("task.get", json!({"task_id": task_id}))
    }

    pub fn cancel(&self, task_id: &str) -> Result<Value, Error> {
        self.call("task.cancel", json!({"task_id": task_id}))
    }
}

/// Convenience key for fresh requests. Persist an application-generated key for durable retries.
pub fn request_key() -> String {
    format!("{}-{}-{}", std::process::id(),
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos(),
        SEQUENCE.fetch_add(1, Ordering::Relaxed))
}
