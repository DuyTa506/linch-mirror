//! The `host` provider: every model call of the agent is made in the client
//! that opened it, through `provider.call` on its connection. The client
//! may stream the response with `provider.event` notifications before its
//! answer; the one read loop files both in the order they were sent.

use std::collections::VecDeque;
use std::fmt;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use async_trait::async_trait;
use futures::future::BoxFuture;
use futures::{FutureExt, StreamExt, stream};
use linch::provider::ProviderStream;
use linch::{
    JsonObject, JsonValue, Provider, ProviderConfig, ProviderError, ProviderEvent, ProviderRequest,
    ScriptedTurn,
};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use super::peer::{CallError, Listening, Peer};
use crate::protocol::{ProviderCallParams, method};

/// The provider of one agent whose config says `"provider": {"id": "host"}`.
pub(super) struct HostProvider {
    agent: String,
    peer: Peer,
    window: u64,
    native: bool,
    calls: AtomicU64,
}

impl fmt::Debug for HostProvider {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HostProvider")
            .field("agent", &self.agent)
            .finish_non_exhaustive()
    }
}

impl HostProvider {
    /// The host's provider for `config`; `None` when it names another one.
    pub(super) fn of(
        config: &ProviderConfig,
        agent: &str,
        peer: &Peer,
    ) -> Option<Arc<dyn Provider>> {
        let ProviderConfig::Host {
            context_window,
            native_output_schema,
        } = config
        else {
            return None;
        };
        Some(Arc::new(Self {
            agent: agent.to_owned(),
            peer: peer.clone(),
            window: context_window.unwrap_or(linch::provider::DEFAULT_CONTEXT_WINDOW),
            native: *native_output_schema,
            calls: AtomicU64::new(0),
        }))
    }
}

#[async_trait]
impl Provider for HostProvider {
    fn id(&self) -> &str {
        "host"
    }

    fn context_window(&self, _model: &str) -> u64 {
        self.window
    }

    fn native_output_schema(&self) -> bool {
        self.native
    }

    async fn stream(
        &self,
        request: ProviderRequest,
        cancel: CancellationToken,
    ) -> Result<ProviderStream, ProviderError> {
        let number = self.calls.fetch_add(1, Ordering::Relaxed) + 1;
        let call_id = format!("{}:call-{number}", self.agent);
        let params = ProviderCallParams {
            agent: self.agent.clone(),
            call_id: call_id.clone(),
            request,
        };
        let params: JsonObject = match serde_json::to_value(params) {
            Ok(JsonValue::Object(params)) => params,
            other => unreachable!("provider.call params encode as an object, got {other:?}"),
        };
        let (listening, events) = self.peer.listen(call_id);
        let peer = self.peer.clone();
        // Dropping it sends `$/cancelRequest`, so the host stops the call.
        let answer =
            async move { peer.call(method::PROVIDER_CALL, params, None, None).await }.boxed();
        let call = Call {
            answer: Some(answer),
            events,
            ready: VecDeque::new(),
            cancel,
            _listening: listening,
        };
        Ok(stream::unfold(call, Call::next).boxed())
    }
}

/// One `provider.call` in progress.
struct Call {
    /// The answer to come; `None` once it came or the call was cancelled.
    answer: Option<BoxFuture<'static, Result<JsonValue, CallError>>>,
    events: mpsc::UnboundedReceiver<Vec<JsonValue>>,
    ready: VecDeque<Result<ProviderEvent, ProviderError>>,
    cancel: CancellationToken,
    _listening: Listening,
}

impl Call {
    async fn next(mut self) -> Option<(Result<ProviderEvent, ProviderError>, Self)> {
        loop {
            if let Some(item) = self.ready.pop_front() {
                if item.is_err() {
                    // An error ends the stream, whatever was sent after it.
                    self.ready.clear();
                    self.answer = None;
                }
                return Some((item, self));
            }
            let answer = self.answer.as_mut()?;
            tokio::select! {
                biased;
                () = self.cancel.cancelled() => self.ready.push_back(Err(ProviderError::Cancelled)),
                Some(events) = self.events.recv() => self.read(events),
                settled = answer => {
                    self.answer = None;
                    // Sent before the answer, so already filed.
                    while let Ok(events) = self.events.try_recv() {
                        self.read(events);
                    }
                    self.settle(settled).await;
                }
            }
        }
    }

    fn read(&mut self, events: Vec<JsonValue>) {
        self.ready.extend(events.into_iter().map(|event| {
            serde_json::from_value(event)
                .map_err(|error| failed(&format!("sent an unreadable event: {error}")))
        }));
    }

    async fn settle(&mut self, settled: Result<JsonValue, CallError>) {
        let turn = match settled {
            Ok(value) => serde_json::from_value::<ScriptedTurn>(value)
                .map_err(|error| failed(&format!("answered badly: {error}"))),
            Err(CallError::Rpc(error)) => Err(failed(&format!("failed: {}", error.message))),
            Err(CallError::Protocol(reason)) => Err(failed(&format!("answered badly: {reason}"))),
            Err(CallError::Cancelled | CallError::Timeout(_)) => Err(ProviderError::Cancelled),
            // The client is gone, and the server drops its runs where they
            // stand: failing the call here would end a run that a later
            // client can resume.
            Err(CallError::Closed) => {
                self.cancel.cancelled().await;
                Err(ProviderError::Cancelled)
            }
        };
        match turn {
            Ok(turn) => {
                self.ready.extend(turn.events.into_iter().map(Ok));
                self.ready.extend(turn.error.map(|error| Err(error.into())));
            }
            Err(error) => self.ready.push_back(Err(error)),
        }
    }
}

/// The host's own failure, which calling again would repeat.
fn failed(what: &str) -> ProviderError {
    ProviderError::InvalidRequest {
        message: format!("the host provider {what}"),
    }
}
