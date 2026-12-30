//! The `host` provider over the connection: the model calls of an agent are
//! made in the client that opened it, through `provider.call`, and may be
//! streamed with `provider.event`.

mod common;

use std::sync::{Arc, Mutex};
use std::time::Duration;

use common::pg::TestDb;
use common::*;
use linch::{Event, ProviderConfig};
use linch_rpc::protocol::{ProviderCallParams, method};
use linch_rpc::{Allowlists, ErrorObject, code};
use serde_json::{Value, json};
use tokio::sync::{Notify, mpsc};

fn config(provider: Value) -> Value {
    let mut config = scripted(vec![], None, "");
    config["provider"] = provider;
    config["spec"]["provider_retry"] = json!({"max_attempts": 2, "base_delay_ms": 1});
    config
}

fn host() -> Value {
    config(json!({"id": "host"}))
}

fn text(text: &str) -> Value {
    serde_json::to_value(text_turn(text)).unwrap()
}

type Calls = Arc<Mutex<Vec<ProviderCallParams>>>;

/// A client that answers each `provider.call` with the next of `answers`.
fn answering(answers: Vec<Result<Value, ErrorObject>>) -> (Rpc, Calls) {
    let calls = Calls::default();
    let seen = Arc::clone(&calls);
    let answers = Arc::new(Mutex::new(answers.into_iter()));
    let rpc = Rpc::with_handler(handler(move |method, params, _| {
        assert_eq!(method, method::PROVIDER_CALL);
        let call = serde_json::from_value(Value::Object(params)).expect("documented params");
        seen.lock().unwrap().push(call);
        let answer = answers.lock().unwrap().next().expect("one call too many");
        async move { answer }
    }));
    (rpc, calls)
}

fn result(ended: &Ended) -> Value {
    let Event::Result(result) = ended.last() else {
        panic!("{:?}", ended.last())
    };
    serde_json::to_value(result).unwrap()
}

#[tokio::test]
async fn a_run_makes_its_model_calls_in_the_client() {
    let first = serde_json::to_value(tool_turn("c1", "Missing", json!({}))).unwrap();
    let (mut rpc, calls) = answering(vec![Ok(first), Ok(text("done"))]);
    let agent = rpc.open(host()).await;
    let run_id = rpc.start(&agent, "s1", "go").await;
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["final_text"], "done");
    let calls = calls.lock().unwrap();
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[0].agent, agent);
    assert_ne!(calls[0].call_id, calls[1].call_id);
    assert_eq!(calls[0].request.model, MODEL);
    assert_eq!(calls[1].request.messages.len(), 3, "prompt, call, result");
}

/// Events the client streams arrive while the call is open, before the
/// events of its answer and in order; those of another call are dropped.
#[tokio::test]
async fn streamed_events_reach_the_run_before_the_answer() {
    let (asked, mut calls) = mpsc::unbounded_channel();
    let answer = Arc::new(Notify::new());
    let go_on = Arc::clone(&answer);
    let mut rpc = Rpc::with_handler(handler(move |_, params, _| {
        let (asked, go_on) = (asked.clone(), Arc::clone(&go_on));
        async move {
            asked.send(params["call_id"].clone()).unwrap();
            go_on.notified().await;
            Ok(json!({"events": [{"type": "text_delta", "text": "c"},
                                 {"type": "message_end", "stop_reason": "end_turn"}]}))
        }
    }));
    let agent = rpc.open(host()).await;
    // The run is acknowledged before its first call, and driven by its task.
    let run_id = rpc.start(&agent, "s1", "go").await;
    let call_id = calls.recv().await.unwrap();
    let delta = |text: &str| json!({"type": "text_delta", "text": text});
    let start = json!({"type": "message_start", "model": MODEL});
    for params in [
        json!({"call_id": "other", "events": [{"type": "nonsense"}]}),
        json!({"call_id": call_id, "events": [start, delta("a")]}),
    ] {
        let sent = rpc.client.notify(method::PROVIDER_EVENT, &params).await;
        sent.unwrap();
    }
    loop {
        let envelope = rpc.next_event(&run_id).await.expect("a delta first");
        if matches!(envelope.event, Event::PartialAssistant(_)) {
            break;
        }
    }
    let params = json!({"call_id": call_id, "events": [delta("b")]});
    let sent = rpc.client.notify(method::PROVIDER_EVENT, &params).await;
    sent.unwrap();
    answer.notify_one();
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["final_text"], "abc");
}

/// The host names its provider's failure by class: a 503 is retried, a
/// context overflow is not.
#[tokio::test]
async fn a_provider_failure_keeps_its_class() {
    let busy = json!({"error": {"type": "status", "status": 503, "message": "busy"}});
    let (mut rpc, calls) = answering(vec![Ok(busy), Ok(text("ok"))]);
    let agent = rpc.open(host()).await;
    let run_id = rpc.start(&agent, "s1", "go").await;
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["final_text"], "ok");
    assert_eq!(calls.lock().unwrap().len(), 2);

    let long = json!({"error": {"type": "context_length", "message": "too long"}});
    let (mut rpc, calls) = answering(vec![Ok(long)]);
    let agent = rpc.open(host()).await;
    let run_id = rpc.start(&agent, "s1", "go").await;
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["subtype"], "error");
    assert_eq!(calls.lock().unwrap().len(), 1);
}

/// A host that fails or answers with something else ends the run with its
/// message, without another call.
#[tokio::test]
async fn a_failing_host_is_not_called_again() {
    for (answer, says) in [
        (Err(ErrorObject::new(-32000, "no route")), "no route"),
        (Ok(json!({"events": [{"type": "nonsense"}]})), "nonsense"),
    ] {
        let (mut rpc, calls) = answering(vec![answer]);
        let agent = rpc.open(host()).await;
        let run_id = rpc.start(&agent, "s1", "go").await;
        let ended = rpc.until_end(&run_id).await;
        assert_eq!(result(&ended)["subtype"], "error");
        let error = (ended.envelopes.iter())
            .map(|e| e.event.to_value().unwrap().to_string())
            .find(|event| event.contains("the host provider"));
        assert!(error.is_some_and(|error| error.contains(says)), "{says}");
        assert_eq!(calls.lock().unwrap().len(), 1);
    }
}

#[tokio::test]
async fn cancelling_the_run_cancels_the_call_in_the_client() {
    let (started, stopped) = (Arc::new(Notify::new()), Arc::new(Notify::new()));
    let (start, stop) = (Arc::clone(&started), Arc::clone(&stopped));
    let mut rpc = Rpc::with_handler(handler(move |_, _, cancel| {
        let (start, stop) = (Arc::clone(&start), Arc::clone(&stop));
        // The client drops the handler once the call is cancelled.
        async move {
            let _stopped = cancel.clone().drop_guard();
            start.notify_one();
            tokio::spawn(async move {
                cancel.cancelled().await;
                stop.notify_one();
            });
            std::future::pending().await
        }
    }));
    let agent = rpc.open(host()).await;
    let run_id = rpc.start(&agent, "s1", "go").await;
    started.notified().await;
    let cancelled = rpc.call(method::RUN_CANCEL, json!({"run_id": run_id}));
    assert_eq!(cancelled.await.unwrap()["cancelled"], true);
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["subtype"], "aborted");
    let told = tokio::time::timeout(Duration::from_secs(10), stopped.notified());
    told.await.expect("the client was told to stop");
}

/// A provider without native structured output gets the final tool, and the
/// window it names is the one the run uses.
#[tokio::test]
async fn the_config_says_what_the_host_provider_supports() {
    let answer = tool_turn("c1", "answer", json!({"n": 1}));
    let (mut rpc, calls) = answering(vec![Ok(serde_json::to_value(answer).unwrap())]);
    let provider = json!({"id": "host", "native_output_schema": false, "context_window": 9000});
    let read: ProviderConfig = serde_json::from_value(provider.clone()).unwrap();
    assert_eq!(serde_json::to_value(read).unwrap(), provider);
    let mut config = config(provider);
    config["spec"]["output_schema"] = json!({"name": "answer", "schema": {"type": "object", "properties": {"n": {"type": "integer"}}}});
    let agent = rpc.open(config).await;
    let run_id = rpc.start(&agent, "s1", "go").await;
    let ended = rpc.until_end(&run_id).await;
    assert_eq!(result(&ended)["structured_output"], json!({"n": 1}));
    let calls = calls.lock().unwrap();
    assert_eq!(calls[0].request.output_schema, None);
    assert_eq!(calls[0].request.tools[0].name, "answer");
}

/// Its calls run past the server's keys and endpoint allowlist, so a
/// tenant's agent has none; nor does one that runs with no client.
#[tokio::test]
async fn only_a_local_client_with_a_live_connection_may_host_a_provider() {
    let remote = Rpc::remote(tenant("acme", Allowlists::new().scripted_provider(true)));
    let mut config = host();
    config["namespace"] = json!("acme");
    assert_eq!(refused(&remote, config).await.as_deref(), Some("provider"));

    let error = Rpc::new()
        .call(
            method::PROVIDER_CAPABILITIES,
            json!({"provider": {"id": "host"}, "model": "m"}),
        )
        .await
        .unwrap_err();
    assert_eq!(code_of(error), code::PROVIDER_UNAVAILABLE);
}

#[tokio::test]
async fn an_agent_with_a_host_provider_does_not_run_in_the_background() {
    let Some(db) = TestDb::empty("host_provider_background").await else {
        return;
    };
    let rpc = Rpc::new();
    let mut config = host();
    config["stores"] = json!({"type": "postgres", "dsn": db.dsn});
    let agent = rpc.open(config).await;
    let params = json!({"agent": agent, "session_id": "s1", "prompt": "go"});
    let error = rpc.call(method::JOB_ENQUEUE, params).await.unwrap_err();
    let linch_rpc::ClientError::Rpc(error) = error else {
        panic!("{error:?}")
    };
    assert_eq!(error.code, code::NOT_BACKGROUND);
    assert_eq!(error.data.unwrap()["reason"], "host_provider");
    db.drop().await;
}
