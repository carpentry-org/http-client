## http-client

An HTTP/HTTPS client for Carp with streaming support, chunked transfer-encoding,
and a reader for server-sent events.

Built on [socket](https://github.com/carpentry-org/socket),
[http](https://github.com/carpentry-org/http), and
[tls](https://github.com/carpentry-org/tls).

## Installation

```clojure
(load "git@github.com:carpentry-org/http-client@0.13.0")
```

Requires OpenSSL for HTTPS support (via the `tls` library). Plain HTTP works
without OpenSSL.

## Usage

### GET

```clojure
(match (Client.get "https://example.com/")
  (Result.Success r) (println* &(Response.body-string &r))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

### POST with headers

```clojure
(match (Client.post "https://api.example.com/data"
         {@"Content-Type" [@"application/json"]}
         "{\"key\": 1}")
  (Result.Success r) (println* &(Response.body-string &r))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

### Custom verb

```clojure
(Client.request "PATCH" "https://api.example.com/x"
                {@"Authorization" [@"Bearer ..."]}
                "{}")
```

### Timeouts and redirect limits

Create a `RequestConfig` to set connect/read timeouts (in seconds) and a
redirect limit:

```clojure
(let [cfg (RequestConfig.init 5 10 10)]  ; 5s connect, 10s read, 10 redirects
  (match (Client.get-with-config "https://example.com/" &cfg)
    (Result.Success r) (println* &(Response.body-string &r))
    (Result.Error e) (IO.errorln &(ClientError.str &e))))
```

All `-with-config` variants accept a `&RequestConfig` as the last argument.
A timeout of 0 or negative (the default) means no timeout. The connect timeout
bounds the TCP connection to each address the host name resolves to and, for
https, the TLS handshake that follows. Each of them gets the full time, and name
resolution is not bounded.

### Streaming

For chunked or long-running responses, use `Client.request-stream` to get a
`ResponseStream` you can poll for chunks as they arrive:

```clojure
(match (Client.request-stream "POST" url headers body)
  (Result.Success stream)
    (do
      (while-do true
        (match (ResponseStream.poll &stream)
          (Maybe.Nothing) (break)
          (Maybe.Just chunk) (IO.print &chunk)))
      (when (Maybe.just? (ResponseStream.error &stream))
        (IO.errorln "the response body was truncated"))
      (ResponseStream.close stream))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

`ResponseStream` handles `Transfer-Encoding: chunked` automatically and
implements the `poll` interface from the
[streams](https://github.com/carpentry-org/streams) library.

`poll` returns `Nothing` at the end of a well-formed body and also when the
framing or the transport failed part-way through it; `ResponseStream.error`
tells the two apart. The buffered request functions (`Client.get`,
`Client.request`, and friends) fold that into their result, so a malformed
chunked body, or a `Content-Length` body that ends short, comes back as
`(Result.Error …)` rather than a short body with a 200 on it. A body delimited
only by the connection closing declares no length to check against, so it is
taken as complete however the connection ends. A read timeout is an error there,
too.

A `Content-Length` body ends at its last byte: the stream does not wait for the
connection to close, and drops anything the server sends after it. A
`Content-Length` that is not a plain number, disagrees with another one, or is
larger than 9223372036854775807 fails the request with `ClientError.Parse`.
HEAD, 1xx, 204 and 304 responses carry no body, so their `Content-Length` is
not checked. Any `Transfer-Encoding` overrides `Content-Length`.

#### Binary bodies

The body of a `Response` is an `(Array Byte)`, so `Client.get` returns an image or
an archive whole. `Response.body-string` returns the body as text, up to its
first NUL byte.

`Client.drain-stream` and `ResponseStream.poll` return a `String`, which can't
hold a NUL byte, so they fail with `ClientError.Parse` on such a body. Read it
with `Client.drain-bytes` or piece by piece with `ResponseStream.poll-bytes`:

```clojure
(match (Client.request-stream "GET" "https://example.com/logo.png" {} "")
  (Result.Success stream)
    (do
      (if (= @(ResponseStream.status-code &stream) 200)
        (match (Client.drain-bytes &stream)
          (Result.Success bytes) (println* (Array.length &bytes))
          (Result.Error e) (IO.errorln &(ClientError.str &e)))
        (IO.errorln "no logo"))
      (ResponseStream.close stream))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

To send one, pass the bytes as the body. Every function that takes a `body`
takes a `String` or an `(Array Byte)`:

```clojure
(match (Client.put "https://example.com/logo.png"
                   {@"Content-Type" [@"image/png"]}
                   &bytes)
  (Result.Success r) (println* (Response.code &r))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

### Server-sent events

`EventStream` reads the events of a `text/event-stream` response, by the rules
that browsers follow:

```clojure
(match (Client.request-stream "GET" url {@"Accept" [@"text/event-stream"]} "")
  (Result.Success body)
    (if (= @(ResponseStream.status-code &body) 200)
      (let-do [events (EventStream.from body)]
        (while-do true
          (match (EventStream.poll &events)
            (Maybe.Nothing) (break)
            (Maybe.Just e)
              (println* (ServerEvent.name &e) ": " (ServerEvent.data &e))))
        (EventStream.close events))
      (do
        (IO.errorln "no events")
        (ResponseStream.close body)))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

Check the status first, as above. An error page has no events in it, and
`EventStream` doesn't call that an error. It doesn't look at the `Content-Type`
either.

`poll` waits for the next event and returns `Nothing` when the stream has ended.
Whether something went wrong can't always be told: a server that sends neither
a `Content-Length` nor chunks, like
[web](https://github.com/carpentry-org/web), gives `EventStream.error` nothing to
go by when the connection breaks. To stay connected, do the same in every case:
wait as long as the server asks for, and make a new request with the last ID.

```clojure
(defn reconnect [url events]
  (let-do [headers {@"Accept" [@"text/event-stream"]}
           id (EventStream.last-id events)
           pause (Maybe.from @(EventStream.retry events) 3000)]
    (unless (String.empty? id) (Map.put! &headers "Last-Event-ID" &[@id]))
    (System.sleep-seconds (inc (/ (dec pause) 1000))) ; whole seconds, rounded up
    (Client.request-stream "GET" url headers "")))
```

If the new stream ends before it has sent an ID, its `last-id` is empty: go on
from the old one then.

A read timeout has to be longer than the server's pause between two events or
comments, because it ends the stream with an error. web sends something every 15
seconds. Without a read timeout, `poll` waits forever on a connection that died
silently.

### Cookie jar

Use a `CookieJar` to store cookies from responses and replay them on
subsequent requests automatically:

```clojure
(let-do [jar (CookieJar.create)]
  (match (Client.get-with-jar "https://example.com/login" &jar)
    (Result.Success r) (println* &(Response.body-string &r))
    (Result.Error e) (IO.errorln &(ClientError.str &e)))
  ; jar now has cookies from the login response
  (match (Client.get-with-jar "https://example.com/dashboard" &jar)
    (Result.Success r) (println* &(Response.body-string &r))
    (Result.Error e) (IO.errorln &(ClientError.str &e))))
```

The jar follows RFC 6265 §5.3 and §5.4. A cookie that arrives with no
`Domain` attribute is host-only: it goes back to the host that set it and to
no subdomain. A `Domain` attribute the responding host does not domain-match
is rejected outright, and so is a single-label one such as `Domain=com`. On
top of that the jar enforces path matching, the `Secure` flag, and expiry;
cookies are deduplicated by name+domain+path and serialized longest path
first. During redirects, cookies from every hop are stored and re-applied for
each new URL.

### Multipart uploads

```clojure
(match (Client.post-multipart "https://example.com/upload"
                              (the (Map String (Array String)) {})
                              &[(Multipart.text-part "field" "value")
                                (Multipart.file-part "upload" "test.txt"
                                                     "text/plain"
                                                     "file contents")])
  (Result.Success r) (println* (Response.code &r))
  (Result.Error e) (IO.errorln &(ClientError.str &e)))
```

The data of a `file-part` can be an `(Array Byte)` as well, for a file that is
not text:

```clojure
(Client.post-multipart "https://example.com/upload" {}
  &[(Multipart.file-part "logo" "logo.png" "image/png" &bytes)])
```

`post-multipart` picks the boundary with `Multipart.boundary-for`, which
checks it against the parts and extends it until it occurs in none of them.
RFC 2046 §5.1.1 requires that, and without it any upload whose contents
happen to contain the delimiter is split in the wrong places by the receiver.

To build the body yourself, pick the boundary the same way:

```clojure
(let [parts [(Multipart.text-part "name" "Carp")]
      boundary (Multipart.boundary-for &parts)]
  (Client.post url
    {@"Content-Type" [(Multipart.content-type-header &boundary)]}
    &(Multipart.encode-bytes &parts &boundary)))
```

`Multipart.encode-bytes` returns an `(Array Byte)`, so a part can hold any bytes.
`Multipart.encode` returns a `String`, which ends at its first NUL byte, so it is
for text parts only.

A CR or LF in a part name, filename or content type is percent-encoded as
`%0D` and `%0A`, so an untrusted field name cannot inject header lines or a
further part into the body. Quotes are backslash-escaped. Values without
those characters are emitted unchanged.

## API

### `Client`

| Function | Purpose |
|----------|---------|
| `Client.get url` | HTTP GET |
| `Client.post url headers body` | HTTP POST |
| `Client.put url headers body` | HTTP PUT |
| `Client.del url` | HTTP DELETE |
| `Client.head url` | HTTP HEAD |
| `Client.patch url headers body` | HTTP PATCH |
| `Client.request verb url headers body` | Generic request |
| `Client.request-with-max-redirects verb url headers body n` | Generic request with custom redirect limit |
| `Client.request-stream verb url headers body` | Returns a `ResponseStream` |
| `Client.request-stream-with-max-redirects verb url headers body n` | Streaming with custom redirect limit |
| `Client.get-with-config url config` | GET with request config |
| `Client.post-with-config url headers body config` | POST with request config |
| `Client.put-with-config url headers body config` | PUT with request config |
| `Client.del-with-config url config` | DELETE with request config |
| `Client.head-with-config url config` | HEAD with request config |
| `Client.patch-with-config url headers body config` | PATCH with request config |
| `Client.post-multipart url headers parts` | POST a multipart/form-data body |
| `Client.post-multipart-with-config url headers parts config` | Multipart POST with request config |
| `Client.request-with-config verb url headers body config` | Generic request with request config |
| `Client.request-stream-with-config verb url headers body config` | Streaming with request config |
| `Client.get-with-jar url jar` | GET with cookie jar |
| `Client.post-with-jar url headers body jar` | POST with cookie jar |
| `Client.put-with-jar url headers body jar` | PUT with cookie jar |
| `Client.del-with-jar url jar` | DELETE with cookie jar |
| `Client.head-with-jar url jar` | HEAD with cookie jar |
| `Client.patch-with-jar url headers body jar` | PATCH with cookie jar |
| `Client.request-with-jar verb url headers body jar` | Generic request with cookie jar |
| `Client.request-stream-with-jar verb url headers body jar` | Streaming with cookie jar |
| `Client.request-with-jar-and-config verb url headers body jar config` | Generic request with jar and config |
| `Client.request-stream-with-jar-and-config verb url headers body jar config` | Streaming with jar and config |

All return `(Result Response ClientError)` (or `(Result ResponseStream ClientError)` for the streaming variants).
A `body` is a `String` or an `(Array Byte)`. Its length is sent as `Content-Length`, in place of one you set yourself, unless you set `Transfer-Encoding` and send a body that is already in that coding.

`ClientError` says what failed and at which stage: `Uri`, `Dns`, `Connect`, `Tls`, `Send`, `Receive`, `Parse` or `Redirect`. `ClientError.str` renders one for a human; `ClientError.retryable?` says whether another attempt could succeed, and `ClientError.delivered?` says whether the server already received the request, so a retry would repeat work it has already done.

```
(match (Client.post url headers body)
  (Result.Success r) (println* &(Response.body-string &r))
  (Result.Error e)
    (if (and (ClientError.retryable? &e) (not (ClientError.delivered? &e)))
      (retry)
      (IO.errorln &(ClientError.str &e))))
```

A server can refuse a body before it has read all of it, with a `413` for example. Over http that answer is a `Success` like any other, so look at the status code; over https the call can still end in a `Send` error.

All methods follow HTTP redirects automatically (up to `Client.default-max-redirects`,
which is 10). For 301/302/303 responses a GET or HEAD keeps its method; any other
method becomes a GET, and the body and the headers describing it (`Content-Type`,
`Content-Length`, …) are dropped. For 307/308 responses the original method and body
are preserved. Use the
`-with-max-redirects` variants to control the limit, or pass 0 to disable.

A relative `Location` is resolved against the URL of the hop that produced it,
following RFC 3986 §5. A `Location` that carries its own scheme is followed as
given.

### `Multipart`

| Function | Purpose |
|----------|---------|
| `Multipart.text-part name value` | A text form field |
| `Multipart.file-part name filename content-type data` | A file upload part; `data` is a `String` or an `(Array Byte)` |
| `Multipart.boundary-for parts` | A boundary that occurs in no part |
| `Multipart.generate-boundary` | A boundary from the clock, unchecked against any payload |
| `Multipart.content-type-header boundary` | The `Content-Type` value for a boundary |
| `Multipart.encode parts boundary` | The encoded body as a `String` |
| `Multipart.encode-bytes parts boundary` | The same as an `(Array Byte)`, for parts that are not text |

### `RequestConfig`

| Function | Purpose |
|----------|---------|
| `RequestConfig.init connect-timeout read-timeout max-redirects` | Create a config (timeouts in seconds, 0 = none) |
| `RequestConfig.default` | Config with no timeouts and 10 max redirects |

### `CookieJar`

| Function | Purpose |
|----------|---------|
| `CookieJar.create` | Create an empty jar |
| `CookieJar.store! jar cookie` | Store a cookie as a domain cookie, replacing duplicates by name+domain+path |
| `CookieJar.store-response! jar response url` | Store a response's cookies, applying RFC 6265 §5.3's origin checks |
| `CookieJar.matching jar url` | Return cookies matching the URL by domain, path, security, and expiry, longest path first |
| `CookieJar.cookie-header jar url` | Build a `Cookie` header value, or `Nothing` if no cookies match |
| `CookieJar.apply-to-headers jar url headers` | Add a `Cookie` header to the headers map |
| `CookieJar.size jar` | Number of stored cookies |
| `CookieJar.clear! jar` | Remove all cookies |

### `Connection`

A union of `(Plain TcpStream)` and `(Secure TlsStream)`. Used internally for
transport dispatch, but exposed in case you want lower-level control.

### `ResponseStream`

| Function | Purpose |
|----------|---------|
| `ResponseStream.poll stream` | Returns `(Maybe String)` — next decoded chunk, or `Nothing` when done |
| `ResponseStream.poll-bytes stream` | The same as `(Maybe (Array Byte))`, for a body that is not text |
| `Client.drain-stream stream` | Returns `(Result String ClientError)` — the whole body |
| `Client.drain-bytes stream` | The same as `(Result (Array Byte) ClientError)`, for a body that is not text |
| `ResponseStream.close stream` | Close the underlying connection |
| `ResponseStream.status-code stream` | The HTTP status code from the response headers |

### `EventStream`

| Function | Purpose |
|----------|---------|
| `EventStream.from stream` | Reads the body of a `ResponseStream` as server-sent events |
| `EventStream.poll events` | Returns `(Maybe ServerEvent)` — the next event, or `Nothing` when the stream has ended |
| `EventStream.error events` | The error that ended the stream, if there is one to see |
| `EventStream.last-id events` | The ID to send as `Last-Event-ID`, or an empty string |
| `EventStream.retry events` | Returns `(Maybe Int)` — the milliseconds to wait before a new request, if the server has sent them |
| `EventStream.close events` | Close the underlying connection |

A `ServerEvent` has a `name` (`message` if the server gave none), its `data`, and
the `id` that is valid for it.

## Notes

- All requests send `Connection: close` for predictable HTTP/1.1 behavior. No
  keep-alive support yet.
- HTTP/2 is not supported.

## Testing

```
carp -x test/http-client.carp
```

Tests hit `example.com` and `httpbin.org`.

<hr/>

Have fun!
