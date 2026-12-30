//! The server request that makes a `host` provider's model calls in the
//! client, `provider.call`, and the client notification that streams one,
//! `provider.event`.

use linch::{JsonValue, ProviderRequest};
use serde::{Deserialize, Serialize};

/// Params of `provider.call`: make one model call. The result is the call's
/// events and how it ended, `{"events"?: [...], "error"?: {...}}`
/// ([`linch::ScriptedTurn`]): the events not sent as `provider.event`
/// before it, then the provider's own failure, by class, so the run's
/// retries, fallbacks and compaction see it as they see an adapter's. An
/// error object is the host's failure, which is not retried.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProviderCallParams {
    /// Agent handle the provider belongs to.
    pub agent: String,
    /// Names the call in `provider.event`; unique per connection.
    pub call_id: String,
    /// The request to send.
    pub request: ProviderRequest,
}

/// Params of the client's `provider.event` notification: the next events
/// of a call whose `provider.call` is not answered yet, in order. An event
/// the server cannot read fails the call. One for a call that is over is
/// dropped.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProviderEventParams {
    /// The call, from its `provider.call`.
    pub call_id: String,
    /// The events, in the [`linch::ProviderEvent`] wire form.
    pub events: Vec<JsonValue>,
}
