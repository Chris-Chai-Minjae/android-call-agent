package com.flip4.bridge;

import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.Socket;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.Base64;

/**
 * Pure JVM self-tests for ControlServer HTTP/WS token auth, AudioStreamServer CTRL_AUTH framing,
 * and Main auth-token-file loading. Zero anonymous inner classes (d8 compatibility).
 */
public final class BridgeAuthSelfTest {

    private BridgeAuthSelfTest() {}

    public static void main(String[] args) throws Exception {
        testReadAuthTokenFile();
        testControlServerWithAuth();
        testControlServerWithoutAuth();
        testAudioStreamServerWithAuth();
        testAudioStreamServerWithoutAuth();
        System.out.println("BridgeAuthSelfTest: ALL PASSED");
    }

    private static void testReadAuthTokenFile() throws Exception {
        Path tmpFile = Files.createTempFile("flip4-token-", ".txt");
        try {
            Files.write(tmpFile, "  secret-lan-token-123 \r\n".getBytes(StandardCharsets.UTF_8));
            assertEquals("secret-lan-token-123", Main.readAuthTokenFile(tmpFile.toString()), "trimmed token");

            Files.write(tmpFile, "   \n ".getBytes(StandardCharsets.UTF_8));
            boolean threwEmpty = false;
            try {
                Main.readAuthTokenFile(tmpFile.toString());
            } catch (IOException expected) {
                threwEmpty = true;
            }
            assertTrue(threwEmpty, "empty token file must throw IOException");
        } finally {
            Files.deleteIfExists(tmpFile);
        }

        boolean threwMissing = false;
        try {
            Main.readAuthTokenFile("/nonexistent/flip4-missing-token.txt");
        } catch (IOException expected) {
            threwMissing = true;
        }
        assertTrue(threwMissing, "missing token file must throw IOException");
    }

    private static void testControlServerWithAuth() throws Exception {
        String token = "bridge-secret-xyz";
        ControlServer server = new ControlServer("127.0.0.1", 0, token, null, null, null, null);
        server.start();
        try {
            int port = server.getLocalPort();
            assertTrue(port > 0, "ephemeral ControlServer port");

            // 1. Missing auth header -> 401
            String noAuthResp = sendHttpGet(port, "/health", null);
            assertTrue(noAuthResp.startsWith("HTTP/1.1 401"), "missing auth must return 401: " + noAuthResp);
            assertTrue(noAuthResp.contains("unauthorized"), "401 JSON body");

            // 2. Wrong Bearer token -> 401
            String wrongBearer = sendHttpGet(port, "/health", "Authorization: Bearer wrong-token\r\n");
            assertTrue(wrongBearer.startsWith("HTTP/1.1 401"), "wrong Bearer must return 401");

            // 3. Valid Bearer token -> 200
            String okBearer = sendHttpGet(port, "/health", "Authorization: Bearer " + token + "\r\n");
            assertTrue(okBearer.startsWith("HTTP/1.1 200"), "valid Bearer must return 200: " + okBearer);
            assertTrue(okBearer.contains("\"status\":\"ok\""), "health body");

            // 4. Valid X-Bridge-Token -> 200
            String okHeader = sendHttpGet(port, "/health", "X-Bridge-Token: " + token + "\r\n");
            assertTrue(okHeader.startsWith("HTTP/1.1 200"), "valid X-Bridge-Token must return 200");

            // 5. Unauthenticated WebSocket /events -> 401 (no 101 upgrade)
            String wsUnauth = sendRawRequest(
                    port,
                    "GET /events HTTP/1.1\r\n"
                            + "Host: 127.0.0.1:" + port + "\r\n"
                            + "Upgrade: websocket\r\n"
                            + "Connection: Upgrade\r\n"
                            + "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                            + "Sec-WebSocket-Version: 13\r\n\r\n");
            assertTrue(wsUnauth.startsWith("HTTP/1.1 401"), "unauth WS must return 401: " + wsUnauth);

            // 6. Authenticated WebSocket /events -> 101 + initial call_state frame
            verifyWsHandshakeAndInitialEvent(port, "Authorization: Bearer " + token + "\r\n");
        } finally {
            server.stop();
        }
    }

    private static void testControlServerWithoutAuth() throws Exception {
        ControlServer server = new ControlServer("127.0.0.1", 0, "", null, null, null, null);
        server.start();
        try {
            int port = server.getLocalPort();
            String okNoAuth = sendHttpGet(port, "/health", null);
            assertTrue(okNoAuth.startsWith("HTTP/1.1 200"), "no-token ControlServer allows /health");
            verifyWsHandshakeAndInitialEvent(port, null);
        } finally {
            server.stop();
        }
    }

    private static void testAudioStreamServerWithAuth() throws Exception {
        String token = "audio-secret-789";
        AudioStreamServer server = new AudioStreamServer("127.0.0.1", 0, token, null);
        server.start();
        try {
            int port = server.getLocalPort();
            assertTrue(port > 0, "ephemeral AudioStreamServer port");

            // 1. Sending CTRL_PING before CTRL_AUTH -> immediate disconnect, zero bytes received
            try (Socket s = new Socket("127.0.0.1", port)) {
                s.setSoTimeout(2000);
                DataOutputStream out = new DataOutputStream(s.getOutputStream());
                out.writeByte(AudioStreamServer.TYPE_CTRL_PING);
                out.writeInt(4);
                out.write("ping".getBytes(StandardCharsets.UTF_8));
                out.flush();
                assertClosedWithoutData(s, "unauthenticated frame must trigger close with 0 bytes");
            }

            // 2. Sending wrong CTRL_AUTH token -> immediate disconnect, zero bytes received
            try (Socket s = new Socket("127.0.0.1", port)) {
                s.setSoTimeout(2000);
                byte[] badToken = "wrong".getBytes(StandardCharsets.UTF_8);
                DataOutputStream out = new DataOutputStream(s.getOutputStream());
                out.writeByte(AudioStreamServer.TYPE_CTRL_AUTH);
                out.writeInt(badToken.length);
                out.write(badToken);
                out.flush();
                assertClosedWithoutData(s, "wrong auth token must trigger close with 0 bytes");
            }

            // 3. Stalled client with no CTRL_AUTH -> closed by 5s server auth timeout with 0 bytes
            try (Socket s = new Socket("127.0.0.1", port)) {
                s.setSoTimeout(7000);
                assertClosedWithoutData(s, "idle unauth client must hit 5s auth timeout");
            }

            // 4. Valid CTRL_AUTH -> receives TYPE_EVENT_STATUS (0x07), then echoes TYPE_CTRL_PING (0x06)
            try (Socket s = new Socket("127.0.0.1", port)) {
                s.setSoTimeout(2000);
                byte[] goodToken = token.getBytes(StandardCharsets.UTF_8);
                DataOutputStream out = new DataOutputStream(s.getOutputStream());
                out.writeByte(AudioStreamServer.TYPE_CTRL_AUTH);
                out.writeInt(goodToken.length);
                out.write(goodToken);
                out.flush();

                DataInputStream in = new DataInputStream(s.getInputStream());
                byte statusType = in.readByte();
                int statusLen = in.readInt();
                byte[] statusPayload = new byte[statusLen];
                in.readFully(statusPayload);
                assertEquals(AudioStreamServer.TYPE_EVENT_STATUS, statusType, "initial frame after auth must be EVENT_STATUS");
                assertTrue(new String(statusPayload, StandardCharsets.UTF_8).contains("streaming"), "status JSON");

                byte[] pingPayload = "hello".getBytes(StandardCharsets.UTF_8);
                out.writeByte(AudioStreamServer.TYPE_CTRL_PING);
                out.writeInt(pingPayload.length);
                out.write(pingPayload);
                out.flush();

                byte replyType = in.readByte();
                int replyLen = in.readInt();
                byte[] replyPayload = new byte[replyLen];
                in.readFully(replyPayload);
                assertEquals(AudioStreamServer.TYPE_CTRL_PING, replyType, "echo CTRL_PING");
                assertEquals("hello", new String(replyPayload, StandardCharsets.UTF_8), "echo payload");
            }
        } finally {
            server.stop();
        }
    }

    private static void testAudioStreamServerWithoutAuth() throws Exception {
        AudioStreamServer server = new AudioStreamServer(0, null);
        server.start();
        try {
            int port = server.getLocalPort();
            try (Socket s = new Socket("127.0.0.1", port)) {
                s.setSoTimeout(2000);
                DataInputStream in = new DataInputStream(s.getInputStream());
                byte statusType = in.readByte();
                int statusLen = in.readInt();
                byte[] statusPayload = new byte[statusLen];
                in.readFully(statusPayload);
                assertEquals(AudioStreamServer.TYPE_EVENT_STATUS, statusType, "no-auth audio server emits initial EVENT_STATUS");
            }
        } finally {
            server.stop();
        }
    }

    private static String sendHttpGet(int port, String path, String extraHeaders) throws IOException {
        String req = "GET " + path + " HTTP/1.1\r\n"
                + "Host: 127.0.0.1:" + port + "\r\n"
                + (extraHeaders != null ? extraHeaders : "")
                + "Connection: close\r\n\r\n";
        return sendRawRequest(port, req);
    }

    private static String sendRawRequest(int port, String rawReq) throws IOException {
        try (Socket s = new Socket("127.0.0.1", port)) {
            s.setSoTimeout(2000);
            OutputStream out = s.getOutputStream();
            out.write(rawReq.getBytes(StandardCharsets.US_ASCII));
            out.flush();
            InputStream in = s.getInputStream();
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            byte[] tmp = new byte[4096];
            int n;
            while ((n = in.read(tmp)) >= 0) {
                buf.write(tmp, 0, n);
            }
            return new String(buf.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    private static void verifyWsHandshakeAndInitialEvent(int port, String extraHeaders) throws Exception {
        String key = "dGhlIHNhbXBsZSBub25jZQ==";
        try (Socket ws = new Socket("127.0.0.1", port)) {
            ws.setSoTimeout(2000);
            OutputStream out = ws.getOutputStream();
            String req = "GET /events HTTP/1.1\r\n"
                    + "Host: 127.0.0.1:" + port + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + key + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + (extraHeaders != null ? extraHeaders : "")
                    + "\r\n";
            out.write(req.getBytes(StandardCharsets.US_ASCII));
            out.flush();

            InputStream in = ws.getInputStream();
            ByteArrayOutputStream hdrBuf = new ByteArrayOutputStream();
            int prev = -1;
            int crlfCount = 0;
            while (true) {
                int b = in.read();
                if (b < 0) {
                    throw new EOFException("WS handshake closed prematurely");
                }
                hdrBuf.write(b);
                if (prev == '\r' && b == '\n') {
                    crlfCount++;
                    if (crlfCount == 2) {
                        break;
                    }
                } else if (b != '\r') {
                    crlfCount = 0;
                }
                prev = b;
            }
            String hdr = new String(hdrBuf.toByteArray(), StandardCharsets.US_ASCII);
            assertTrue(hdr.contains("101 Switching Protocols"), "WS upgrade expected 101: " + hdr);

            MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
            String expectedAccept = Base64.getEncoder().encodeToString(
                    sha1.digest((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").getBytes(StandardCharsets.US_ASCII)));
            assertTrue(hdr.contains(expectedAccept), "WS Sec-WebSocket-Accept mismatch");

            int b0 = in.read();
            int b1 = in.read();
            assertTrue((b0 & 0x0F) == 0x1, "expected text frame opcode");
            int len = b1 & 0x7F;
            if (len == 126) {
                len = ((in.read() & 0xFF) << 8) | (in.read() & 0xFF);
            }
            byte[] payload = new byte[len];
            int off = 0;
            while (off < len) {
                int n = in.read(payload, off, len - off);
                if (n < 0) {
                    throw new EOFException("truncated WS frame");
                }
                off += n;
            }
            String text = new String(payload, StandardCharsets.UTF_8);
            assertTrue(text.contains("call_state"), "expected initial call_state WS payload: " + text);
        }
    }

    private static void assertClosedWithoutData(Socket s, String message) throws IOException {
        try {
            int b = s.getInputStream().read();
            if (b >= 0) {
                throw new AssertionError(
                        message + ": expected close without data, but read byte 0x" + Integer.toHexString(b));
            }
        } catch (SocketTimeoutException timeout) {
            throw new AssertionError(message + ": timed out waiting for server close", timeout);
        } catch (SocketException | EOFException closedWithoutData) {
            // macOS may deliver TCP RST (Connection reset) when unread client bytes remain at close
        }
    }

    private static void assertEquals(int expected, int actual, String msg) {
        if (expected != actual) {
            throw new AssertionError(msg + ": expected " + expected + " got " + actual);
        }
    }

    private static void assertEquals(String expected, String actual, String msg) {
        if (!expected.equals(actual)) {
            throw new AssertionError(msg + ": expected '" + expected + "' got '" + actual + "'");
        }
    }

    private static void assertTrue(boolean cond, String msg) {
        if (!cond) {
            throw new AssertionError(msg);
        }
    }
}
