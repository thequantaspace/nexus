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

//! RoomStore: call rooms and their participant counts. Signalling-level bookkeeping, no media.
//!
//! The handlers depend on the trait only. `MemoryRooms` serves tests and STORE_BACKEND=memory;
//! `RedisRooms` keeps each room in the hash `video:room:<id>` with a 24 h TTL, and one Lua EVAL
//! checks and increments the participant count, so the cap holds across replicas.

use std::collections::HashMap;
use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::Mutex;
use std::time::Duration;

use crate::resp::{self, Connection, Value};

/// Rooms expire a day after they are created; joining doesn't extend them.
pub const ROOM_TTL: Duration = Duration::from_secs(24 * 60 * 60);

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Room {
    pub id: String,
    pub name: String,
    pub max_participants: u32,
    pub participants: u32,
    /// Unix seconds.
    pub created_at: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum JoinError {
    NotFound,
    Full,
    Unavailable(String),
}

/// The backend failed or timed out. The text is an error class, never a key, value or password.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unavailable(pub String);

impl fmt::Display for Unavailable {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

pub trait RoomStore: Send + Sync {
    /// Stores a new room with zero participants.
    fn create(&self, room: Room) -> BoxFuture<'_, Result<(), Unavailable>>;
    fn get<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<Option<Room>, Unavailable>>;
    /// Adds one participant unless the room is full. Returns the new count.
    fn join<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<u32, JoinError>>;
    fn ping(&self) -> BoxFuture<'_, Result<(), Unavailable>>;
}

/// One process only.
#[derive(Default)]
pub struct MemoryRooms {
    rooms: Mutex<HashMap<String, Room>>,
}

impl RoomStore for MemoryRooms {
    fn create(&self, room: Room) -> BoxFuture<'_, Result<(), Unavailable>> {
        self.rooms.lock().unwrap().insert(room.id.clone(), room);
        Box::pin(async { Ok(()) })
    }

    fn get<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<Option<Room>, Unavailable>> {
        let room = self.rooms.lock().unwrap().get(id).cloned();
        Box::pin(async move { Ok(room) })
    }

    fn join<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<u32, JoinError>> {
        let result = match self.rooms.lock().unwrap().get_mut(id) {
            None => Err(JoinError::NotFound),
            Some(r) if r.participants >= r.max_participants => Err(JoinError::Full),
            Some(r) => {
                r.participants += 1;
                Ok(r.participants)
            }
        };
        Box::pin(async move { result })
    }

    fn ping(&self) -> BoxFuture<'_, Result<(), Unavailable>> {
        Box::pin(async { Ok(()) })
    }
}

const CREATE: &str = "redis.call('HSET', KEYS[1], 'name', ARGV[1], 'maxParticipants', ARGV[2], \
     'participants', 0, 'createdAt', ARGV[3]) \
     redis.call('EXPIRE', KEYS[1], ARGV[4]) return 1";

/// -1: no such room, -2: full, otherwise the new count.
const JOIN: &str = "local max = redis.call('HGET', KEYS[1], 'maxParticipants') \
     if not max then return -1 end \
     local n = tonumber(redis.call('HGET', KEYS[1], 'participants')) \
     if n >= tonumber(max) then return -2 end \
     return redis.call('HINCRBY', KEYS[1], 'participants', 1)";

/// The tenant's Redis over TLS. One connection, opened lazily and dropped after any error so the
/// next call reconnects (and rereads the certificate files).
pub struct RedisRooms {
    opts: resp::Options,
    conn: tokio::sync::Mutex<Option<Connection>>,
}

pub fn key(id: &str) -> String {
    format!("video:room:{id}")
}

impl RedisRooms {
    pub fn new(opts: resp::Options) -> Self {
        Self {
            opts,
            conn: tokio::sync::Mutex::new(None),
        }
    }

    /// Runs `op` on the connection, connecting first if needed. The connection is taken out of
    /// the slot while `op` runs and put back only on success, so a failed command, or a future
    /// dropped mid-command (a readiness deadline, a client that went away), drops the connection
    /// instead of leaving an unread reply for the next command.
    async fn with<T>(
        &self,
        op: impl for<'c> FnOnce(&'c mut Connection) -> BoxFuture<'c, Result<T, resp::Error>>,
    ) -> Result<T, Unavailable> {
        let mut guard = self.conn.lock().await;
        let mut conn = match guard.take() {
            Some(conn) => conn,
            None => Connection::connect(&self.opts).await.map_err(unavailable)?,
        };
        let result = op(&mut conn).await;
        if result.is_ok() {
            *guard = Some(conn);
        }
        result.map_err(unavailable)
    }
}

fn unavailable(e: resp::Error) -> Unavailable {
    Unavailable(e.to_string())
}

impl RoomStore for RedisRooms {
    fn create(&self, room: Room) -> BoxFuture<'_, Result<(), Unavailable>> {
        Box::pin(async move {
            let k = key(&room.id);
            let max = room.max_participants.to_string();
            let created = room.created_at.to_string();
            let ttl = ROOM_TTL.as_secs().to_string();
            self.with(|c| {
                Box::pin(async move {
                    let args: [&[u8]; 4] = [
                        room.name.as_bytes(),
                        max.as_bytes(),
                        created.as_bytes(),
                        ttl.as_bytes(),
                    ];
                    c.eval(CREATE, &[&k], &args).await.map(|_| ())
                })
            })
            .await
        })
    }

    fn get<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<Option<Room>, Unavailable>> {
        Box::pin(async move {
            let k = key(id);
            let fields = self
                .with(|c| Box::pin(async move { c.hgetall(&k).await }))
                .await?;
            if fields.is_empty() {
                return Ok(None);
            }
            let num = |f: &str| fields.get(f).and_then(|v| v.parse::<u64>().ok());
            match (
                fields.get("name"),
                num("maxParticipants"),
                num("participants"),
                num("createdAt"),
            ) {
                (Some(name), Some(max), Some(n), Some(created)) => Ok(Some(Room {
                    id: id.to_owned(),
                    name: name.clone(),
                    max_participants: u32::try_from(max).unwrap_or(u32::MAX),
                    participants: u32::try_from(n).unwrap_or(u32::MAX),
                    created_at: created,
                })),
                _ => Err(Unavailable("redis: malformed room hash".to_owned())),
            }
        })
    }

    fn join<'a>(&'a self, id: &'a str) -> BoxFuture<'a, Result<u32, JoinError>> {
        Box::pin(async move {
            let k = key(id);
            let reply = self
                .with(|c| Box::pin(async move { c.eval(JOIN, &[&k], &[]).await }))
                .await
                .map_err(|e| JoinError::Unavailable(e.0))?;
            match reply {
                Value::Integer(-1) => Err(JoinError::NotFound),
                Value::Integer(-2) => Err(JoinError::Full),
                Value::Integer(n) if n > 0 => Ok(u32::try_from(n).unwrap_or(u32::MAX)),
                _ => Err(JoinError::Unavailable(
                    "redis: protocol: unexpected join reply".to_owned(),
                )),
            }
        })
    }

    fn ping(&self) -> BoxFuture<'_, Result<(), Unavailable>> {
        Box::pin(async move { self.with(|c| Box::pin(c.ping())).await })
    }
}
