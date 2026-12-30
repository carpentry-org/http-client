#!/usr/bin/env python3
"""Minimal local test server for the http-client suite.

Reimplements just the httpbin-style endpoints the tests exercise, plus a
basic HTML site at `/`, so the suite never touches the public internet.
Run one instance per origin: `python3 server.py <port>`. All routes are
served on every port; the cross-origin test just points at a second port.
"""

import hashlib
import socket
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, unquote_to_bytes

# bodies for /binary/<name>/<framing>; "png" is a signature and an IHDR chunk
BINARY = {
    "png": bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    ),
    "lead": b"\0abc",
    "trail": b"abc\0",
    "every": bytes(range(256)) * 48,
    "empty": b"",
}

INDEX_HTML = "<!doctype html>\n<html><head><title>test</title></head><body>ok</body></html>\n"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- helpers ------------------------------------------------------------
    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, code, location):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _raw(self, header_line, body):
        self.wfile.write(
            b"HTTP/1.1 200 OK\r\n"
            + header_line
            + b"\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )

    def _chunked_raw(self, body):
        """Chunked response whose body bytes are written exactly as given."""
        self.wfile.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        if self.command != "HEAD":
            self.wfile.write(body)

    def _framed(self, fields, body, hold=0):
        """A 200 with raw framing fields and body, kept open for `hold` seconds."""
        self.wfile.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            + fields
            + b"Connection: close\r\n\r\n"
        )
        if self.command != "HEAD":
            self.wfile.write(body)
        time.sleep(hold)

    def _length_body(self, declared, sent):
        return (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(declared).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + sent
        )

    def _abort(self, raw):
        """Writes raw bytes, then resets the connection instead of closing it."""
        self.wfile.write(raw)
        time.sleep(0.25)  # give the client time to read before the reset lands
        self.connection.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
        self.connection.close()
        self.close_connection = True

    def _body_bytes(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(n) if n else b""

    def _sent(self):
        """The declared body, dropping a client that stalls, and what follows it."""
        self.connection.settimeout(3)
        body = self._body_bytes()
        self.connection.settimeout(0.05)
        try:
            return body, self.rfile.read1(65536)
        except OSError:
            return body, b""

    def _headers_dump(self):
        return "".join(f"{k}: {v}\n" for k, v in self.headers.items())

    def _sends(self, *parts):
        """Writes each part in its own send, pausing between them."""
        for i, part in enumerate(parts):
            if i:
                time.sleep(0.2)
            self.wfile.write(part)

    # -- routing ------------------------------------------------------------
    def _route(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # http.server decodes the request line as latin-1; recover the bytes.
        try:
            upath = path.encode("iso-8859-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            upath = path

        # /echo-path: the answering port plus the requested path and query
        if path == "/echo-path":
            q = "?" + parsed.query if parsed.query else ""
            port = self.server.server_address[1]
            return self._send(200, f"{port} {path}{q}")

        # a base path with a multi-byte segment, redirecting one level up
        if upath == "/\u00fc/from":
            return self._redirect(302, "../echo-path")

        # with a query, root echoes like /echo-path so "/?…" redirects can be asserted
        if path == "/":
            if parsed.query:
                port = self.server.server_address[1]
                return self._send(200, f"{port} /?{parsed.query}")
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if path == "/get":
            return self._send(200, "ok")
        if path == "/delete":
            return self._send(200, "deleted")
        if path == "/headers":
            return self._send(200, self._headers_dump())
        if path == "/post":
            return self._send(200, self._body_bytes())
        # /echo: method, length, SHA-256 (cut), first bytes and type of the body;
        # bytes past Content-Length are counted after a `+`
        if path == "/echo":
            body, extra = self._sent()
            size = f"{len(body)}+{len(extra)}" if extra else len(body)
            digest = hashlib.sha256(body).hexdigest()[:16]
            ctype = self.headers.get("Content-Type", "-")
            return self._send(
                200, f"{self.command} {size} {digest} {body[:8].hex() or '-'} {ctype}"
            )
        # /fields: method, body as in /echo, then the fields that frame and route a
        # request, with a `|` between repeated ones
        if path == "/fields":
            body, extra = self._sent()
            fields = ("Content-Length", "Transfer-Encoding", "Host", "Connection")
            values = ["|".join(self.headers.get_all(name, ["-"])) for name in fields]
            return self._send(
                200, " ".join([self.command, f"{len(body)}+{len(extra)}", *values])
            )
        # /parts: a line per part of a multipart body, its header lines and its data
        if path == "/parts":
            delimiter = b"\r\n--" + self.headers.get_boundary().encode()
            first, *parts, last = (b"\r\n" + self._sent()[0]).split(delimiter)
            lines = []
            for part in parts:
                head, _, data = part.partition(b"\r\n\r\n")
                lines.append(" | ".join(head.decode().split("\r\n")[1:] + [data.hex()]))
            framed = first == b"" and last == b"--\r\n"
            return self._send(200, "\n".join(lines + ["end" if framed else "broken"]))
        if path == "/cookies":
            return self._send(200, "cookies: " + self.headers.get("Cookie", ""))

        # /redirect/<n>: n hops, landing on /get
        if path.startswith("/redirect/"):
            n = int(path.rsplit("/", 1)[1])
            return self._redirect(302, f"/redirect/{n-1}" if n > 1 else "/get")

        # /absolute-redirect/1: 302 with an absolute Location built from the
        # server's own bound port (not the client's Host header, which may
        # omit the port).
        if path.startswith("/absolute-redirect/"):
            port = self.server.server_address[1]
            return self._redirect(302, f"http://127.0.0.1:{port}/get")

        # /redirect-to?url=<url>&status_code=<code>
        if path == "/redirect-to":
            url = unquote(qs.get("url", ["/get"])[0])
            code = int(qs.get("status_code", ["302"])[0])
            return self._redirect(code, url)

        # /cookies/set/<name>/<value>: set cookie then 302 to /cookies
        if path.startswith("/cookies/set/"):
            parts = path[len("/cookies/set/"):].split("/")
            name, value = parts[0], parts[1]
            self.send_response(302)
            self.send_header("Location", "/cookies")
            self.send_header("Set-Cookie", f"{name}={value}; Path=/")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        # /delay/<n>: sleep n seconds then 200 (drives read-timeout tests)
        if path.startswith("/delay/"):
            time.sleep(min(int(path.rsplit("/", 1)[1]), 15))
            return self._send(200, "slow")

        # /chunked-utf8/<n>: n chunks of multi-byte UTF-8, several chunks per
        # TCP write. Both properties matter: the decoder must advance by bytes,
        # not characters, and it only shows when a decoded chunk leaves data
        # behind it in the buffer.
        if path.startswith("/chunked-utf8/"):
            n = min(int(path.rsplit("/", 1)[1]), 500)
            piece = "größer — „quoted“ ".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            batch = b""
            for i in range(n):
                batch += b"%x\r\n%s\r\n" % (len(piece), piece)
                if (i + 1) % 4 == 0:
                    self.wfile.write(batch)
                    batch = b""
            if batch:
                self.wfile.write(batch)
            self.wfile.write(b"0\r\n\r\n")
            return

        # /chunked-folded: a chunked body announced across two Transfer-Encoding
        # lines, the last one odd-cased.
        if path == "/chunked-folded":
            body = b"folded-chunked-body"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Transfer-Encoding", "gzip")
            self.send_header("Transfer-Encoding", "Chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
            return

        # chunked framing faults, each written as raw bytes so the exact wire
        # form reaches the client
        if path == "/chunked-bad-hex":
            return self._chunked_raw(b"zz\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-hex-prefix":
            return self._chunked_raw(b"0x5\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-truncated":
            return self._chunked_raw(b"10\r\nshort")
        if path == "/chunked-no-terminator":
            return self._chunked_raw(b"5\r\nhello\r\n")
        if path == "/chunked-missing-crlf":
            return self._chunked_raw(b"5\r\nhelloXX0\r\n\r\n")
        if path == "/chunked-cr-close":
            return self._chunked_raw(b"5\r\nhello\r")
        # one chunk whose size line and CRLF each arrive in pieces
        if path == "/chunked-split":
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._chunked_raw(b"5")
            for piece in (b"\r\nhello", b"\r", b"\n0\r\n\r\n"):
                time.sleep(0.05)
                self.wfile.write(piece)
            return
        if path == "/chunked-leading-space":
            return self._chunked_raw(b" 5\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-trailing-space":
            return self._chunked_raw(b"5 \r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-leading-tab":
            return self._chunked_raw(b"\t5\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-stray-cr":
            return self._chunked_raw(b"5\r\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-padded-zero":
            return self._chunked_raw(b"5\r\nhello\r\n 0 \r\n\r\n")
        if path == "/chunked-zero-trailing-space":
            return self._chunked_raw(b"5\r\nhello\r\n0 \r\n\r\n")

        # a chunk size above 16 MiB, whose data is never sent, so the size
        # line alone decides the outcome
        if path == "/chunked-oversize":
            return self._chunked_raw(b"1000001\r\nhello")

        # one chunk whose second half arrives 10 s after the first
        if path == "/chunked-held-half":
            self._chunked_raw(b"b\r\nhello ")
            time.sleep(10)
            self.wfile.write(b"world\r\n0\r\n\r\n")
            return
        # one 1 MiB chunk of numbered lines
        if path == "/chunked-large":
            body = b"".join(b"%07d\n" % i for i in range(131072))
            return self._chunked_raw(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))

        # a well-formed body with a chunk extension and a trailer section
        if path == "/chunked-ext":
            return self._chunked_raw(b"5;name=value\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-ext-space":
            return self._chunked_raw(b"5 ;name\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-ext-tab":
            return self._chunked_raw(b"5\t;name\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-trailer":
            return self._chunked_raw(
                b"5\r\nhello\r\n0\r\nX-Checksum: abc\r\nX-More: 1\r\n\r\n"
            )

        # Content-Length framing, each written as raw bytes
        if path == "/length-extra":
            return self._framed(b"Content-Length: 5\r\n", b"helloEXTRA")
        if path == "/length-extra-late":
            self._framed(b"Content-Length: 5\r\n", b"hel", hold=0.2)
            self.wfile.write(b"loEXTRA")
            return
        if path == "/length-held":
            return self._framed(b"Content-Length: 5\r\n", b"hello", hold=10)
        if path == "/length-zero-held":
            return self._framed(b"Content-Length: 0\r\n", b"", hold=10)
        if path == "/no-length-held":
            return self._framed(b"", b"hello", hold=10)
        if path == "/length-negative":
            return self._framed(b"Content-Length: -5\r\n", b"hello")
        if path == "/length-empty":
            return self._framed(b"Content-Length: \r\n", b"hello")
        if path == "/length-junk":
            return self._framed(b"Content-Length: 5x\r\n", b"hel")
        if path == "/length-plus":
            return self._framed(b"Content-Length: +5\r\n", b"hel")
        if path == "/length-list":
            return self._framed(b"Content-Length: 5, 5\r\n", b"helloEXTRA")
        if path == "/length-list-conflict":
            return self._framed(b"Content-Length: 5, 6\r\n", b"hello")
        if path == "/length-lines":
            return self._framed(
                b"Content-Length: 5\r\ncontent-length: 5\r\n", b"helloEXTRA"
            )
        if path == "/length-lines-conflict":
            return self._framed(b"Content-Length: 3\r\nContent-Length: 5\r\n", b"hello")
        if path == "/length-max":
            return self._framed(b"Content-Length: 2147483647\r\n", b"hello")
        if path == "/length-over-max":
            return self._framed(b"Content-Length: 2147483648\r\n", b"hello")
        if path == "/length-wraps":
            return self._framed(b"Content-Length: 4294967301\r\n", b"hello")
        if path == "/length-long-max":
            return self._framed(b"Content-Length: 9223372036854775807\r\n", b"hello")
        if path == "/length-over-long-max":
            return self._framed(b"Content-Length: 9223372036854775808\r\n", b"hello")
        if path == "/length-long-wraps":
            return self._framed(
                b"Content-Length: 18446744073709551621\r\n", b"hello"
            )
        # /binary/<name>/<framing>: head and body in one write; `extra` sends more
        # than Content-Length says and `short` less
        if path.startswith("/binary/"):
            name, framing = path.split("/")[2:]
            body = BINARY[name]
            if framing == "chunked":
                parts = [body[i : i + 7] for i in range(0, len(body), 7)]
                framed = b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in parts)
                fields, sent = b"Transfer-Encoding: chunked\r\n", framed + b"0\r\n\r\n"
            elif framing == "close":
                fields, sent = b"", body
            else:
                declared = len(body) + (1 if framing == "short" else 0)
                fields = b"Content-Length: %d\r\n" % declared
                sent = body + (b"\0extra" if framing == "extra" else b"")
            self.wfile.write(
                b"HTTP/1.1 200 OK\r\n" + fields + b"Connection: close\r\n\r\n" + sent
            )
            return
        # /events/<framing>[-<end>]?<stream>: an event stream, percent-encoded, with an
        # `&` between parts that are sent on their own. It ends properly, or is `cut`
        # off, `reset`, or `held` open for 10 s. Another framing gets an error page.
        if path.startswith("/events/"):
            framing, _, end = path[len("/events/") :].partition("-")
            if framing not in ("chunked", "length", "close"):
                return self._send(404, "<html>\n\nnot found\n\n</html>\n", "text/html")
            parts = [unquote_to_bytes(part) for part in parsed.query.split("&")]
            fields = b""
            if framing == "chunked":
                fields = b"Transfer-Encoding: chunked\r\n"
                parts = [b"%x\r\n%s\r\n" % (len(p), p) for p in parts if p]
                if not end:
                    parts.append(b"0\r\n\r\n")
            elif framing == "length":
                fields = b"Content-Length: %d\r\n" % sum(map(len, parts))
            head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            self._sends(head + fields + b"Connection: close\r\n\r\n", *parts)
            if end == "reset":
                self._abort(b"")
            if end == "held":
                time.sleep(10)
            return
        # a text chunk, then one with a NUL
        if path == "/chunked-late-nul":
            return self._chunked_raw(b"3\r\nabc\r\n2\r\n\0d\r\n0\r\n\r\n")

        if path == "/chunked-nul-size":
            return self._chunked_raw(b"5\0junk\r\nhello\r\n0\r\n\r\n")
        if path == "/chunked-lone-cr":
            return self._chunked_raw(b"5\r\nhello\rX0\r\n\r\n")
        if path == "/chunked-bad-length":
            return self._framed(
                b"Transfer-Encoding: chunked\r\nContent-Length: abc\r\n",
                b"5\r\nhello\r\n0\r\n\r\n",
            )
        if path == "/coded-length":
            return self._framed(
                b"Transfer-Encoding: xchunked\r\nContent-Length: 5\r\n", b"helloEXTRA"
            )
        if path == "/no-content-bad-length":
            self.wfile.write(
                b"HTTP/1.1 204 No Content\r\nContent-Length: abc\r\n"
                b"Connection: close\r\n\r\n"
            )
            return

        # /not-chunked: `chunked` as a substring of another coding token, with a
        # plain Content-Length body.
        if path == "/not-chunked":
            return self._send(
                200, "plain-body", extra=[("Transfer-Encoding", "xchunked")]
            )

        # Content-Length bodies that end in a connection reset rather than a
        # clean close, and one that ends short with a clean close.
        if path == "/reset-complete":
            return self._abort(self._length_body(10, b"complete!!"))
        if path == "/reset-short":
            return self._abort(self._length_body(64, b"only-ten-b"))
        if path == "/close-short":
            self.wfile.write(self._length_body(64, b"only-ten-b"))
            self.close_connection = True
            return
        if path == "/reset-no-length":
            return self._abort(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Connection: close\r\n\r\neof-delimited"
            )

        # /reject-early: answers without draining the request body, then resets,
        # which is what a 413, 401 or 400 on an upload looks like on the wire.
        if path == "/reject-early":
            return self._abort(
                b"HTTP/1.1 413 Payload Too Large\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 17\r\nConnection: close\r\n\r\n"
                b"payload too large"
            )

        # answers from the head and closes, which resets a client that still sends
        if path == "/refuse":
            return self._send(413, "payload too large")
        if path == "/refuse-cut":
            self.wfile.write(b"HTTP/1.1 413 Payload Too Large\r\nContent-")
        if path in ("/refuse-cut", "/refuse-silent"):
            self.close_connection = True
            return

        # /header-utf8 and /header-continuation: header values that are not
        # ASCII, written as raw bytes so the exact encoding reaches the client.
        if path == "/header-utf8":
            return self._raw(b"Server: caf\xc3\xa9", b"HELLO-BODY")
        if path == "/header-continuation":
            return self._raw(b"X-Weird: \x80\x80\x80\x80\x80", b"HELLO-BODY")

        # 1xx interim responses ahead of the final one, written as raw bytes
        cont = b"HTTP/1.1 100 Continue\r\n\r\n"
        hints = (
            b"HTTP/1.1 103 Early Hints\r\n"
            b"Link: </style.css>; rel=preload; as=style\r\n"
            b"Link: </app.js>; rel=preload; as=script\r\n\r\n"
        )
        final = self._length_body(10, b"" if self.command == "HEAD" else b"final-body")
        chunked = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
        )
        if path == "/interim-continue":
            return self._sends(cont + final)
        if path == "/interim-hints":
            return self._sends(hints + chunked)
        if path == "/interim-held":
            self._sends(hints + chunked)
            time.sleep(10)
            return
        if path == "/interim-many":
            return self._sends(
                cont + b"HTTP/1.1 102 Processing\r\n\r\n" + hints + final
            )
        if path == "/interim-split":
            return self._sends(cont, final)
        if path == "/interim-partial":
            return self._sends(hints + final[:30], final[30:])
        if path.startswith("/interim-flood/"):
            return self._sends(cont * int(path.rsplit("/", 1)[1]) + final)
        if path == "/interim-redirect":
            return self._sends(
                cont + b"HTTP/1.1 302 Found\r\nLocation: /get\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
        if path == "/interim-cookie":
            return self._sends(
                b"HTTP/1.1 103 Early Hints\r\nSet-Cookie: interim=leaked; Path=/\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nSet-Cookie: final=kept; Path=/\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n\r\nok"
            )
        if path == "/interim-close":
            return self._sends(cont)
        if path == "/switching-data":
            return self._sends(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: example\r\n"
                b"Connection: Upgrade\r\n\r\nraw"
            )
        if path == "/switching":
            return self._sends(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: example\r\n"
                b"Connection: Upgrade\r\n\r\n"
            )

        # heads cut short before the blank line, and one written in two parts
        partial = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
        if path == "/partial-head-held":
            self.wfile.write(partial)
            time.sleep(10)
            return
        if path == "/partial-head-reset":
            return self._abort(partial)
        if path == "/head-split":
            return self._sends(
                partial, b"Content-Length: 2\r\nConnection: close\r\n\r\nok"
            )

        # /head-cut/<n>: the second write starts n bytes into the blank line
        if path.startswith("/head-cut/"):
            n = int(path.rsplit("/", 1)[1])
            head = partial + b"Content-Length: 2\r\nConnection: close\r\n\r\n"
            cut = len(head) - 4 + n
            return self._sends(head[:cut], head[cut:] + b"ok")
        if path == "/head-nul":
            self.wfile.write(partial + b"X-A: a\0b\r\nContent-Length: 2\r\n\r\nok")
            return

        return self._send(404, "not found")

    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_POST(self):
        self._route()

    def do_PUT(self):
        self._route()

    def do_PATCH(self):
        self._route()

    def do_DELETE(self):
        self._route()

    def log_message(self, *args):
        pass  # keep test output clean


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
