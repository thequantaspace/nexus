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

//! A minimal Redis client: RESP2 over TLS, for the tenant's Redis.
//!
//! The tenant Redis serves TLS only and requires a client certificate (`tls-auth-clients yes`), so we
//! connect with SNI `redis`, trust `ca.crt` from the pod's TLS directory, show the pod's own
//! certificate, and then send `AUTH <password>`. We support only the commands Nexus uses: PING,
//! PUBLISH, SUBSCRIBE, EVAL, HGETALL and EXPIRE, plus `command` for anything else.
//!
//! This file is self-contained and identical in realtime-gateway and video (`diff` keeps them equal).
//! It needs `tokio` (features `net`, `io-util`, `time`), `tokio-rustls`, `rustls` with `ring`, and
//! `socket2` for TCP keepalive.
//! Errors never carry the password, a key, a value or the server's error text: only its first word.

use std::collections::HashMap;
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;
use tokio_rustls::TlsConnector;
use tokio_rustls::client::TlsStream;

/// The TLS server name we expect on the Redis certificate: the Service name in the tenant namespace.
pub const SERVER_NAME: &str = "redis";
/// The bound on connecting (TCP, TLS and AUTH) and on each command's round trip.
pub const TIMEOUT: Duration = Duration::from_secs(2);
/// TCP keepalive: the idle time before the first probe and the gap between probes. With
/// `KEEPALIVE_PROBES` unanswered probes a dead peer fails the connection in about a minute, which
/// matters for a subscription: it waits for messages without a timeout.
pub const KEEPALIVE: Duration = Duration::from_secs(15);
const KEEPALIVE_PROBES: u32 = 3;

const MAX_LINE: u64 = 64 * 1024;
const MAX_BULK: usize = 8 * 1024 * 1024;
const MAX_ARRAY: usize = 1024 * 1024;
const MAX_DEPTH: usize = 16;

/// Where and how to connect. `Debug` never prints the password.
#[derive(Clone)]
pub struct Options {
    pub host: String,
    pub port: u16,
    pub password: String,
    /// Holds `ca.crt`, `tls.crt` and `tls.key`, as mounted from the pod's `<service>-tls` Secret.
    pub tls_dir: PathBuf,
}

impl fmt::Debug for Options {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Options")
            .field("host", &self.host)
            .field("port", &self.port)
            .field("password", &"<redacted>")
            .field("tls_dir", &self.tls_dir)
            .finish()
    }
}

/// A RESP2 reply. `Bulk(None)` and `Array(None)` are Redis nulls.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Value {
    Simple(String),
    Error(String),
    Integer(i64),
    Bulk(Option<Vec<u8>>),
    Array(Option<Vec<Value>>),
}

/// What went wrong. `Server` holds only the first word of the error reply, such as `WRONGPASS`.
#[derive(Debug)]
pub enum Error {
    Io(std::io::Error),
    Tls(String),
    Timeout,
    Protocol(&'static str),
    Server(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Io(e) => write!(f, "redis: io: {}", e.kind()),
            Error::Tls(e) => write!(f, "redis: tls: {e}"),
            Error::Timeout => write!(f, "redis: timeout"),
            Error::Protocol(what) => write!(f, "redis: protocol: {what}"),
            Error::Server(code) => write!(f, "redis: server error {code}"),
        }
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::Io(e)
    }
}

/// One published message, as a subscriber receives it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Message {
    pub channel: String,
    pub payload: Vec<u8>,
}

/// One connection. It is not shared: wrap it in a mutex, or open one per task.
pub struct Connection<S = TlsStream<TcpStream>> {
    io: BufReader<S>,
}

impl Connection {
    /// Connects over TLS and authenticates, within `TIMEOUT`. The certificate files are read on
    /// every call, so a reconnect picks up a renewed certificate.
    pub async fn connect(opts: &Options) -> Result<Self, Error> {
        tokio::time::timeout(TIMEOUT, async {
            let tls = client_config(&opts.tls_dir)?;
            let tcp = TcpStream::connect((opts.host.as_str(), opts.port)).await?;
            tcp.set_nodelay(true)?;
            let keepalive = socket2::TcpKeepalive::new()
                .with_time(KEEPALIVE)
                .with_interval(KEEPALIVE)
                .with_retries(KEEPALIVE_PROBES);
            socket2::SockRef::from(&tcp).set_tcp_keepalive(&keepalive)?;
            let name = ServerName::try_from(SERVER_NAME).map_err(|e| Error::Tls(e.to_string()))?;
            let stream = TlsConnector::from(tls).connect(name, tcp).await?;
            let mut conn = Connection::new(stream);
            conn.auth(&opts.password).await?;
            Ok(conn)
        })
        .await
        .map_err(|_| Error::Timeout)?
    }
}

fn client_config(dir: &Path) -> Result<Arc<rustls::ClientConfig>, Error> {
    let tls = |e: &dyn fmt::Display| Error::Tls(e.to_string());
    // ring, as in the server config: aws-lc-rs would need cmake in the builder image.
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut roots = rustls::RootCertStore::empty();
    for ca in CertificateDer::pem_file_iter(dir.join("ca.crt")).map_err(|e| tls(&e))? {
        roots.add(ca.map_err(|e| tls(&e))?).map_err(|e| tls(&e))?;
    }
    let chain = CertificateDer::pem_file_iter(dir.join("tls.crt"))
        .map_err(|e| tls(&e))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| tls(&e))?;
    let key = PrivateKeyDer::from_pem_file(dir.join("tls.key")).map_err(|e| tls(&e))?;
    let config = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| tls(&e))?
        .with_root_certificates(roots)
        .with_client_auth_cert(chain, key)
        .map_err(|e| tls(&e))?;
    Ok(Arc::new(config))
}

impl<S: AsyncRead + AsyncWrite + Unpin> Connection<S> {
    /// Wraps an established stream, such as a TLS stream or, in tests, an in-memory pipe.
    pub fn new(stream: S) -> Self {
        Self {
            io: BufReader::new(stream),
        }
    }

    /// Sends one command and reads its reply, within `TIMEOUT`. An error reply is `Error::Server`.
    pub async fn command(&mut self, args: &[&[u8]]) -> Result<Value, Error> {
        let reply = tokio::time::timeout(TIMEOUT, async {
            self.write_command(args).await?;
            self.read_value().await
        })
        .await
        .map_err(|_| Error::Timeout)??;
        match reply {
            Value::Error(text) => Err(Error::Server(error_code(&text))),
            v => Ok(v),
        }
    }

    /// `AUTH <password>`.
    pub async fn auth(&mut self, password: &str) -> Result<(), Error> {
        expect_ok(self.command(&[b"AUTH", password.as_bytes()]).await?)
    }

    /// `PING`; succeeds on `PONG`.
    pub async fn ping(&mut self) -> Result<(), Error> {
        match self.command(&[b"PING"]).await? {
            Value::Simple(s) if s == "PONG" => Ok(()),
            _ => Err(Error::Protocol("unexpected PING reply")),
        }
    }

    /// `PUBLISH`; returns how many subscribers received the message.
    pub async fn publish(&mut self, channel: &str, payload: &[u8]) -> Result<i64, Error> {
        integer(
            self.command(&[b"PUBLISH", channel.as_bytes(), payload])
                .await?,
        )
    }

    /// `EVAL script numkeys key... arg...`; returns the script's reply as is.
    pub async fn eval(
        &mut self,
        script: &str,
        keys: &[&str],
        args: &[&[u8]],
    ) -> Result<Value, Error> {
        let numkeys = keys.len().to_string();
        let mut cmd: Vec<&[u8]> = vec![b"EVAL", script.as_bytes(), numkeys.as_bytes()];
        cmd.extend(keys.iter().map(|k| k.as_bytes()));
        cmd.extend_from_slice(args);
        self.command(&cmd).await
    }

    /// `HGETALL`; an absent key is an empty map. Fields and values must be UTF-8.
    pub async fn hgetall(&mut self, key: &str) -> Result<HashMap<String, String>, Error> {
        let Value::Array(Some(items)) = self.command(&[b"HGETALL", key.as_bytes()]).await? else {
            return Err(Error::Protocol("unexpected HGETALL reply"));
        };
        if items.len() % 2 != 0 {
            return Err(Error::Protocol("odd HGETALL reply"));
        }
        let mut map = HashMap::with_capacity(items.len() / 2);
        let mut it = items.into_iter();
        while let (Some(field), Some(value)) = (it.next(), it.next()) {
            map.insert(text(field)?, text(value)?);
        }
        Ok(map)
    }

    /// `EXPIRE key seconds`; true when the key exists and got the timeout.
    pub async fn expire(&mut self, key: &str, seconds: u64) -> Result<bool, Error> {
        let secs = seconds.to_string();
        Ok(integer(
            self.command(&[b"EXPIRE", key.as_bytes(), secs.as_bytes()])
                .await?,
        )? == 1)
    }

    /// `SUBSCRIBE`; the connection becomes a subscription and takes no other command.
    pub async fn subscribe(mut self, channels: &[&str]) -> Result<Subscription<S>, Error> {
        if channels.is_empty() {
            return Err(Error::Protocol("SUBSCRIBE needs a channel"));
        }
        let mut cmd: Vec<&[u8]> = vec![b"SUBSCRIBE"];
        cmd.extend(channels.iter().map(|c| c.as_bytes()));
        tokio::time::timeout(TIMEOUT, async {
            self.write_command(&cmd).await?;
            for _ in channels {
                match self.read_value().await? {
                    Value::Array(Some(v)) if v.first() == Some(&bulk("subscribe")) => {}
                    Value::Error(text) => return Err(Error::Server(error_code(&text))),
                    _ => return Err(Error::Protocol("unexpected SUBSCRIBE reply")),
                }
            }
            Ok(())
        })
        .await
        .map_err(|_| Error::Timeout)??;
        Ok(Subscription { conn: self })
    }

    async fn write_command(&mut self, args: &[&[u8]]) -> Result<(), Error> {
        let mut buf = Vec::with_capacity(16 + args.iter().map(|a| a.len() + 16).sum::<usize>());
        buf.extend_from_slice(format!("*{}\r\n", args.len()).as_bytes());
        for a in args {
            buf.extend_from_slice(format!("${}\r\n", a.len()).as_bytes());
            buf.extend_from_slice(a);
            buf.extend_from_slice(b"\r\n");
        }
        let w = self.io.get_mut();
        w.write_all(&buf).await?;
        w.flush().await?;
        Ok(())
    }

    /// Reads one reply. Arrays are read with an explicit stack, so nesting needs no recursion.
    async fn read_value(&mut self) -> Result<Value, Error> {
        let mut stack: Vec<(usize, Vec<Value>)> = Vec::new();
        loop {
            let line = self.read_line().await?;
            let (kind, rest) = line
                .split_first()
                .ok_or(Error::Protocol("empty reply line"))?;
            let rest =
                std::str::from_utf8(rest).map_err(|_| Error::Protocol("non-UTF-8 header"))?;
            let mut value = match kind {
                b'+' => Value::Simple(rest.to_owned()),
                b'-' => Value::Error(rest.to_owned()),
                b':' => Value::Integer(rest.parse().map_err(|_| Error::Protocol("bad integer"))?),
                b'$' => Value::Bulk(self.read_bulk(length(rest, MAX_BULK)?).await?),
                b'*' => match length(rest, MAX_ARRAY)? {
                    None => Value::Array(None),
                    Some(0) => Value::Array(Some(Vec::new())),
                    Some(n) => {
                        if stack.len() == MAX_DEPTH {
                            return Err(Error::Protocol("reply nested too deep"));
                        }
                        stack.push((n, Vec::with_capacity(n.min(64))));
                        continue;
                    }
                },
                _ => return Err(Error::Protocol("unknown reply type")),
            };
            // Fold the finished value into its parents, closing every array it completes.
            loop {
                let Some((remaining, items)) = stack.last_mut() else {
                    return Ok(value);
                };
                items.push(value);
                *remaining -= 1;
                if *remaining > 0 {
                    break;
                }
                let (_, items) = stack.pop().expect("stack is not empty");
                value = Value::Array(Some(items));
            }
        }
    }

    async fn read_line(&mut self) -> Result<Vec<u8>, Error> {
        let mut line = Vec::new();
        (&mut self.io)
            .take(MAX_LINE)
            .read_until(b'\n', &mut line)
            .await?;
        if line.is_empty() {
            return Err(Error::Io(std::io::ErrorKind::UnexpectedEof.into()));
        }
        if !line.ends_with(b"\r\n") {
            return Err(Error::Protocol("reply line without CRLF"));
        }
        line.truncate(line.len() - 2);
        Ok(line)
    }

    async fn read_bulk(&mut self, len: Option<usize>) -> Result<Option<Vec<u8>>, Error> {
        let Some(len) = len else { return Ok(None) };
        let mut buf = vec![0; len + 2];
        self.io.read_exact(&mut buf).await?;
        if !buf.ends_with(b"\r\n") {
            return Err(Error::Protocol("bulk string without CRLF"));
        }
        buf.truncate(len);
        Ok(Some(buf))
    }
}

/// A connection after SUBSCRIBE. It only receives.
pub struct Subscription<S = TlsStream<TcpStream>> {
    conn: Connection<S>,
}

impl<S: AsyncRead + AsyncWrite + Unpin> Subscription<S> {
    /// Waits, without a timeout, for the next published message. Other pushes are skipped.
    pub async fn next_message(&mut self) -> Result<Message, Error> {
        loop {
            let Value::Array(Some(items)) = self.conn.read_value().await? else {
                return Err(Error::Protocol("unexpected push"));
            };
            let mut it = items.into_iter();
            if let (Some(kind), Some(Value::Bulk(Some(channel))), Some(Value::Bulk(Some(payload)))) =
                (it.next(), it.next(), it.next())
                && kind == bulk("message")
            {
                let channel =
                    String::from_utf8(channel).map_err(|_| Error::Protocol("non-UTF-8 channel"))?;
                return Ok(Message { channel, payload });
            }
        }
    }
}

fn bulk(s: &str) -> Value {
    Value::Bulk(Some(s.as_bytes().to_vec()))
}

fn length(s: &str, max: usize) -> Result<Option<usize>, Error> {
    if s == "-1" {
        return Ok(None);
    }
    match s.parse::<usize>() {
        Ok(n) if n <= max => Ok(Some(n)),
        _ => Err(Error::Protocol("bad or oversized length")),
    }
}

fn error_code(text: &str) -> String {
    text.split_whitespace().next().unwrap_or("ERR").to_owned()
}

fn expect_ok(v: Value) -> Result<(), Error> {
    match v {
        Value::Simple(s) if s == "OK" => Ok(()),
        _ => Err(Error::Protocol("expected OK")),
    }
}

fn integer(v: Value) -> Result<i64, Error> {
    match v {
        Value::Integer(n) => Ok(n),
        _ => Err(Error::Protocol("expected an integer")),
    }
}

fn text(v: Value) -> Result<String, Error> {
    match v {
        Value::Bulk(Some(b)) => String::from_utf8(b).map_err(|_| Error::Protocol("non-UTF-8 text")),
        _ => Err(Error::Protocol("expected a bulk string")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{DuplexStream, duplex};

    /// A fake server: it reads the client's bytes and answers with canned replies, in order.
    fn pair(
        replies: &'static [&'static [u8]],
    ) -> (Connection<DuplexStream>, tokio::task::JoinHandle<Vec<u8>>) {
        let (client, mut server) = duplex(64 * 1024);
        let task = tokio::spawn(async move {
            let mut seen = Vec::new();
            for reply in replies {
                let mut buf = [0u8; 4096];
                let n = server.read(&mut buf).await.unwrap();
                seen.extend_from_slice(&buf[..n]);
                server.write_all(reply).await.unwrap();
            }
            seen
        });
        (Connection::new(client), task)
    }

    #[tokio::test]
    async fn encodes_commands_as_arrays_of_bulk_strings() {
        let (mut c, task) = pair(&[b"+OK\r\n"]);
        c.auth("s3cret").await.unwrap();
        drop(c);
        assert_eq!(task.await.unwrap(), b"*2\r\n$4\r\nAUTH\r\n$6\r\ns3cret\r\n");
    }

    #[tokio::test]
    async fn typed_commands_parse_their_replies() {
        let (mut c, _task) = pair(&[
            b"+PONG\r\n",
            b":2\r\n",
            b"*4\r\n$4\r\nname\r\n$4\r\nroom\r\n$3\r\nmax\r\n$1\r\n2\r\n",
            b"*0\r\n",
            b":1\r\n",
            b":0\r\n",
            b"*2\r\n:1\r\n$-1\r\n",
        ]);
        c.ping().await.unwrap();
        assert_eq!(c.publish("events", b"{}").await.unwrap(), 2);
        let h = c.hgetall("video:room:1").await.unwrap();
        assert_eq!(h.get("name").map(String::as_str), Some("room"));
        assert_eq!(h.get("max").map(String::as_str), Some("2"));
        assert!(c.hgetall("absent").await.unwrap().is_empty());
        assert!(c.expire("k", 60).await.unwrap());
        assert!(!c.expire("absent", 60).await.unwrap());
        assert_eq!(
            c.eval("return 1", &["k"], &[b"a"]).await.unwrap(),
            Value::Array(Some(vec![Value::Integer(1), Value::Bulk(None)]))
        );
    }

    #[tokio::test]
    async fn eval_sends_numkeys_keys_then_args() {
        let (mut c, task) = pair(&[b":1\r\n"]);
        c.eval("s", &["k1", "k2"], &[b"a"]).await.unwrap();
        drop(c);
        assert_eq!(
            task.await.unwrap(),
            b"*6\r\n$4\r\nEVAL\r\n$1\r\ns\r\n$1\r\n2\r\n$2\r\nk1\r\n$2\r\nk2\r\n$1\r\na\r\n"
        );
    }

    #[tokio::test]
    async fn nested_arrays_and_nulls_parse() {
        let (mut c, _task) = pair(&[b"*3\r\n*2\r\n+a\r\n:-5\r\n*-1\r\n$0\r\n\r\n"]);
        assert_eq!(
            c.command(&[b"X"]).await.unwrap(),
            Value::Array(Some(vec![
                Value::Array(Some(vec![Value::Simple("a".into()), Value::Integer(-5)])),
                Value::Array(None),
                Value::Bulk(Some(Vec::new())),
            ]))
        );
    }

    #[tokio::test]
    async fn error_replies_keep_only_their_code() {
        let (mut c, _task) =
            pair(&[b"-WRONGPASS invalid username-password pair or user is disabled.\r\n"]);
        let err = c.auth("nope-password").await.unwrap_err();
        assert!(
            matches!(&err, Error::Server(code) if code == "WRONGPASS"),
            "{err:?}"
        );
        assert_eq!(err.to_string(), "redis: server error WRONGPASS");
    }

    #[tokio::test]
    async fn malformed_replies_are_protocol_errors() {
        for reply in [
            &b"?x\r\n"[..],
            b":12x\r\n",
            b"$3\r\nabcd\r\n",
            b"+no-crlf\n",
        ] {
            let (client, mut server) = duplex(1024);
            server.write_all(reply).await.unwrap();
            let mut c = Connection::new(client);
            let err = c.read_value().await.unwrap_err();
            assert!(matches!(err, Error::Protocol(_)), "{reply:?}: {err:?}");
        }
    }

    #[tokio::test]
    async fn a_closed_stream_is_an_io_error() {
        let (client, server) = duplex(1024);
        drop(server);
        let mut c = Connection::new(client);
        assert!(matches!(c.ping().await.unwrap_err(), Error::Io(_)));
    }

    #[tokio::test]
    async fn subscription_yields_messages_and_skips_other_pushes() {
        let (client, mut server) = duplex(64 * 1024);
        let task = tokio::spawn(async move {
            let mut buf = [0u8; 1024];
            let n = server.read(&mut buf).await.unwrap();
            assert_eq!(&buf[..n], b"*2\r\n$9\r\nSUBSCRIBE\r\n$2\r\nev\r\n");
            server
                .write_all(b"*3\r\n$9\r\nsubscribe\r\n$2\r\nev\r\n:1\r\n")
                .await
                .unwrap();
            server
                .write_all(b"*2\r\n$4\r\npong\r\n$0\r\n\r\n*3\r\n$7\r\nmessage\r\n$2\r\nev\r\n$5\r\nhello\r\n")
                .await
                .unwrap();
            server
        });
        let mut sub = Connection::new(client).subscribe(&["ev"]).await.unwrap();
        let m = sub.next_message().await.unwrap();
        assert_eq!(
            m,
            Message {
                channel: "ev".into(),
                payload: b"hello".to_vec()
            }
        );
        drop(task.await.unwrap());
        assert!(matches!(
            sub.next_message().await.unwrap_err(),
            Error::Io(_)
        ));
    }

    #[test]
    fn options_debug_hides_the_password() {
        let o = Options {
            host: "redis".into(),
            port: 6379,
            password: "hunter2-very-secret".into(),
            tls_dir: "/etc/nexus/tls".into(),
        };
        assert!(!format!("{o:?}").contains("hunter2"));
    }

    #[tokio::test]
    async fn connect_without_certificates_fails_cleanly() {
        let o = Options {
            host: "127.0.0.1".into(),
            port: 1,
            password: "pw".into(),
            tls_dir: "/nonexistent".into(),
        };
        assert!(matches!(Connection::connect(&o).await, Err(Error::Tls(_))));
    }
}
