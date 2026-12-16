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

//! The RoomStore contract, on MemoryRooms and, when configured, on a real Redis.
//!
//! Set VIDEO_TEST_REDIS_HOST, _PORT, _PASSWORD and _TLS_DIR (ca.crt, tls.crt, tls.key) to run it
//! against the tenant Redis, for example through a port-forward with a client certificate from
//! the tenant CA. VIDEO_TEST_REDIS_REQUIRED=1 makes a missing configuration fail.

use std::sync::Arc;

use video::app::new_uuid;
use video::resp;
use video::rooms::{JoinError, MemoryRooms, ROOM_TTL, RedisRooms, Room, RoomStore};

fn redis() -> Option<RedisRooms> {
    let get = |k: &str| std::env::var(format!("VIDEO_TEST_REDIS_{k}")).ok();
    match (get("HOST"), get("PASSWORD"), get("TLS_DIR")) {
        (Some(host), Some(password), Some(tls_dir)) => Some(RedisRooms::new(resp::Options {
            host,
            port: get("PORT").map_or(6379, |p| p.parse().unwrap()),
            password,
            tls_dir: tls_dir.into(),
        })),
        _ => {
            assert!(
                get("REQUIRED").as_deref() != Some("1"),
                "VIDEO_TEST_REDIS_REQUIRED=1 but VIDEO_TEST_REDIS_* is incomplete"
            );
            None
        }
    }
}

fn stores() -> Vec<(&'static str, Arc<dyn RoomStore>)> {
    let mut all: Vec<(&'static str, Arc<dyn RoomStore>)> =
        vec![("memory", Arc::new(MemoryRooms::default()))];
    if let Some(r) = redis() {
        all.push(("redis", Arc::new(r)));
    }
    all
}

fn room(max: u32) -> Room {
    Room {
        id: new_uuid().unwrap(),
        name: "Standup".to_owned(),
        max_participants: max,
        participants: 0,
        created_at: 1_797_336_000,
    }
}

#[tokio::test]
async fn create_get_and_cap() {
    for (name, store) in stores() {
        store.ping().await.unwrap();
        let r = room(2);
        store.create(r.clone()).await.unwrap();
        assert_eq!(store.get(&r.id).await.unwrap(), Some(r.clone()), "{name}");
        assert_eq!(store.join(&r.id).await, Ok(1), "{name}");
        assert_eq!(store.join(&r.id).await, Ok(2), "{name}");
        assert_eq!(store.join(&r.id).await, Err(JoinError::Full), "{name}");
        assert_eq!(store.get(&r.id).await.unwrap().unwrap().participants, 2);
        let missing = new_uuid().unwrap();
        assert_eq!(store.get(&missing).await.unwrap(), None, "{name}");
        assert_eq!(
            store.join(&missing).await,
            Err(JoinError::NotFound),
            "{name}"
        );
    }
}

#[tokio::test]
async fn concurrent_joins_never_pass_the_cap() {
    for (name, store) in stores() {
        let r = room(3);
        store.create(r.clone()).await.unwrap();
        let joins: Vec<_> = (0..10)
            .map(|_| {
                let (store, id) = (store.clone(), r.id.clone());
                tokio::spawn(async move { store.join(&id).await })
            })
            .collect();
        let mut ok = 0;
        for j in joins {
            match j.await.unwrap() {
                Ok(_) => ok += 1,
                Err(JoinError::Full) => {}
                Err(e) => panic!("{name}: {e:?}"),
            }
        }
        assert_eq!(ok, 3, "{name}");
    }
}

#[test]
fn rooms_live_a_day() {
    assert_eq!(ROOM_TTL.as_secs(), 86_400);
    assert_eq!(video::rooms::key("abc"), "video:room:abc");
}
