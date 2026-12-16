// Copyright 2026 The Nexus Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Fan-out of events to every replica's sockets.
//!
//! A `Hub` delivers an event to the sockets of this replica. A `PubSub` carries an event to the
//! hub of every replica: the memory one is this replica only, and the Redis one publishes to the
//! tenant's Redis, where each replica's subscriber task hands it to its own hub.

use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use tokio::sync::{Mutex, broadcast};

use crate::resp::{self, Connection};

/// The Redis channel every replica subscribes to.
pub const CHANNEL: &str = "realtime:events";
/// Events a slow socket may fall behind by before it skips some.
const HUB_CAPACITY: usize = 1024;
const MAX_BACKOFF: Duration = Duration::from_secs(10);

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// This replica's sockets. Cloning shares the same hub.
#[derive(Clone)]
pub struct Hub {
    tx: broadcast::Sender<Arc<str>>,
}

impl Default for Hub {
    fn default() -> Self {
        Self::new()
    }
}

impl Hub {
    pub fn new() -> Self {
        Self {
            tx: broadcast::channel(HUB_CAPACITY).0,
        }
    }

    /// A receiver for every event delivered from now on.
    pub fn subscribe(&self) -> broadcast::Receiver<Arc<str>> {
        self.tx.subscribe()
    }

    /// Hands an event (a complete frame) to every local socket. No sockets is not an error.
    pub fn deliver(&self, frame: Arc<str>) {
        let _ = self.tx.send(frame);
    }
}

/// Carries a frame to every replica.
pub trait PubSub: Send + Sync {
    fn publish<'a>(&'a self, frame: &'a str) -> BoxFuture<'a, Result<(), resp::Error>>;
    /// The readiness check.
    fn ping(&self) -> BoxFuture<'_, Result<(), resp::Error>>;
    /// Whether events published by other replicas reach this replica's hub.
    fn subscribed(&self) -> bool;
}

/// One replica, no Redis: unit tests and STORE_BACKEND=memory.
pub struct MemoryPubSub {
    hub: Hub,
}

impl MemoryPubSub {
    pub fn new(hub: Hub) -> Self {
        Self { hub }
    }
}

impl PubSub for MemoryPubSub {
    fn publish<'a>(&'a self, frame: &'a str) -> BoxFuture<'a, Result<(), resp::Error>> {
        Box::pin(async move {
            self.hub.deliver(frame.into());
            Ok(())
        })
    }

    fn ping(&self) -> BoxFuture<'_, Result<(), resp::Error>> {
        Box::pin(async { Ok(()) })
    }

    fn subscribed(&self) -> bool {
        true
    }
}

/// Publishes through the tenant's Redis on one shared connection, reconnecting on failure.
pub struct RedisPubSub {
    opts: resp::Options,
    conn: Mutex<Option<Connection>>,
    subscribed: Arc<AtomicBool>,
}

impl RedisPubSub {
    pub fn new(opts: resp::Options) -> Self {
        Self {
            opts,
            conn: Mutex::new(None),
            subscribed: Arc::new(AtomicBool::new(false)),
        }
    }

    /// The flag `run_subscriber` keeps: set while its subscription is live, so readiness fails
    /// while this replica would miss other replicas' events.
    pub fn subscribed_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.subscribed)
    }

    /// Runs `op` on the shared connection. A cached connection that fails is dropped and the
    /// call is tried once more on a fresh one, so a Redis restart costs no event. The connection
    /// is out of the slot while `op` runs and goes back only on success, so a future dropped
    /// mid-command (a readiness deadline) drops the connection instead of leaving an unread reply.
    async fn run(&self, op: Op<'_>) -> Result<(), resp::Error> {
        let mut guard = self.conn.lock().await;
        if let Some(mut conn) = guard.take() {
            match op.on(&mut conn).await {
                Err(resp::Error::Server(code)) => {
                    // A server error reply was read in full, so the connection is still in step.
                    *guard = Some(conn);
                    return Err(resp::Error::Server(code));
                }
                Err(_) => {}
                ok => {
                    *guard = Some(conn);
                    return ok;
                }
            }
        }
        let mut conn = Connection::connect(&self.opts).await?;
        let result = op.on(&mut conn).await;
        if result.is_ok() {
            *guard = Some(conn);
        }
        result
    }
}

#[derive(Clone, Copy)]
enum Op<'a> {
    Ping,
    Publish(&'a [u8]),
}

impl Op<'_> {
    async fn on(self, conn: &mut Connection) -> Result<(), resp::Error> {
        match self {
            Op::Ping => conn.ping().await,
            Op::Publish(frame) => conn.publish(CHANNEL, frame).await.map(|_| ()),
        }
    }
}

impl PubSub for RedisPubSub {
    fn publish<'a>(&'a self, frame: &'a str) -> BoxFuture<'a, Result<(), resp::Error>> {
        Box::pin(self.run(Op::Publish(frame.as_bytes())))
    }

    fn ping(&self) -> BoxFuture<'_, Result<(), resp::Error>> {
        Box::pin(self.run(Op::Ping))
    }

    fn subscribed(&self) -> bool {
        self.subscribed.load(Ordering::SeqCst)
    }
}

/// Subscribes this replica to `CHANNEL` and delivers every message to `hub`, forever. After a
/// failure it reconnects with backoff; events published while it is away are lost, which is the
/// realtime contract: history comes from messaging. `subscribed` is set while the subscription
/// is live. A dead Redis peer is noticed by TCP keepalive on the connection (resp.rs), which
/// fails `next_message` instead of leaving it waiting forever.
pub async fn run_subscriber(
    opts: resp::Options,
    hub: Hub,
    subscribed: Arc<AtomicBool>,
    log: impl Fn(&str, &resp::Error),
) {
    let mut backoff = Duration::from_millis(250);
    loop {
        match Connection::connect(&opts).await {
            Ok(conn) => match conn.subscribe(&[CHANNEL]).await {
                Ok(mut sub) => {
                    subscribed.store(true, Ordering::SeqCst);
                    backoff = Duration::from_millis(250);
                    loop {
                        match sub.next_message().await {
                            Ok(m) => match String::from_utf8(m.payload) {
                                Ok(frame) => hub.deliver(frame.into()),
                                Err(_) => log(
                                    "dropped a non-UTF-8 event",
                                    &resp::Error::Protocol("utf-8"),
                                ),
                            },
                            Err(e) => {
                                subscribed.store(false, Ordering::SeqCst);
                                log("subscription lost", &e);
                                break;
                            }
                        }
                    }
                }
                Err(e) => log("subscribe failed", &e),
            },
            Err(e) => log("redis connect failed", &e),
        }
        tokio::time::sleep(backoff).await;
        backoff = (backoff * 2).min(MAX_BACKOFF);
    }
}
