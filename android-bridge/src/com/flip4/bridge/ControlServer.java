package com.flip4.bridge;

import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

public final class ControlServer implements TelecomController.StateListener, SmsController.SmsListener {

    private static final String WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

    private final String bindHost;
    private final int port;
    private final byte[] authTokenBytes;
    private final DeviceInspector inspector;
    private final TelecomController telecom;
    private final TelephonyAudioEngine audioEngine;
    private final SmsController smsController;
    private final List<WsSession> wsClients = new CopyOnWriteArrayList<>();
    private final AtomicBoolean running = new AtomicBoolean(false);
    private final ExecutorService executor = Executors.newCachedThreadPool(r -> {
        Thread t = new Thread(r, "flip4-http-worker");
        t.setDaemon(true);
        return t;
    });

    private volatile ServerSocket serverSocket;

    public ControlServer(
            int port,
            DeviceInspector inspector,
            TelecomController telecom,
            TelephonyAudioEngine audioEngine) {
        this("127.0.0.1", port, "", inspector, telecom, audioEngine, null);
    }

    public ControlServer(
            int port,
            DeviceInspector inspector,
            TelecomController telecom,
            TelephonyAudioEngine audioEngine,
            SmsController smsController) {
        this("127.0.0.1", port, "", inspector, telecom, audioEngine, smsController);
    }

    public ControlServer(
            String bindHost,
            int port,
            String authToken,
            DeviceInspector inspector,
            TelecomController telecom,
            TelephonyAudioEngine audioEngine,
            SmsController smsController) {
        String cleanHost = bindHost == null ? "" : bindHost.trim();
        this.bindHost = cleanHost.isEmpty() ? "127.0.0.1" : cleanHost;
        this.port = port;
        String cleanToken = authToken == null ? "" : authToken.trim();
        this.authTokenBytes = cleanToken.isEmpty() ? null : cleanToken.getBytes(StandardCharsets.UTF_8);
        this.inspector = inspector;
        this.telecom = telecom;
        this.audioEngine = audioEngine;
        this.smsController = smsController;
    }

    public int getLocalPort() {
        ServerSocket ss = serverSocket;
        return ss != null ? ss.getLocalPort() : port;
    }

    public static boolean isAuthorizedHeaders(Map<String, String> headers, byte[] expectedTokenBytes) {
        if (expectedTokenBytes == null || expectedTokenBytes.length == 0) {
            return true;
        }
        if (headers == null || headers.isEmpty()) {
            return false;
        }
        String authHeader = headers.get("authorization");
        if (authHeader != null) {
            String trimmed = authHeader.trim();
            if (trimmed.length() > 7 && trimmed.substring(0, 7).equalsIgnoreCase("Bearer ")) {
                String candidate = trimmed.substring(7).trim();
                if (!candidate.isEmpty()
                        && MessageDigest.isEqual(candidate.getBytes(StandardCharsets.UTF_8), expectedTokenBytes)) {
                    return true;
                }
            }
        }
        String bridgeToken = headers.get("x-bridge-token");
        if (bridgeToken != null) {
            String candidate = bridgeToken.trim();
            if (!candidate.isEmpty()
                    && MessageDigest.isEqual(candidate.getBytes(StandardCharsets.UTF_8), expectedTokenBytes)) {
                return true;
            }
        }
        return false;
    }

    public void start() throws IOException {
        if (!running.compareAndSet(false, true)) {
            return;
        }
        if (telecom != null) {
            telecom.addListener(this);
        }
        if (smsController != null) {
            smsController.addListener(this);
        }
        serverSocket = new ServerSocket(port, 32, InetAddress.getByName(bindHost));
        Thread acceptThread = new Thread(this::acceptLoop, "flip4-http-accept");
        acceptThread.setDaemon(true);
        acceptThread.start();
    }

    public void stop() {
        running.set(false);
        if (telecom != null) {
            telecom.removeListener(this);
        }
        if (smsController != null) {
            smsController.removeListener(this);
        }
        for (WsSession ws : wsClients) {
            ws.close();
        }
        wsClients.clear();
        ServerSocket ss = serverSocket;
        serverSocket = null;
        if (ss != null) {
            try {
                ss.close();
            } catch (IOException ignored) {
            }
        }
        executor.shutdownNow();
    }

    @Override
    public void onCallStateChanged(String eventJson) {
        broadcastWsText(eventJson);
    }

    @Override
    public void onSmsReceived(String eventJson) {
        broadcastWsText(eventJson);
    }

    private void broadcastWsText(String eventJson) {
        for (WsSession ws : wsClients) {
            if (!ws.sendText(eventJson)) {
                wsClients.remove(ws);
                ws.close();
            }
        }
    }

    private void acceptLoop() {
        while (running.get()) {
            try {
                Socket socket = serverSocket.accept();
                executor.submit(() -> handleConnection(socket));
            } catch (IOException e) {
                if (running.get()) {
                    try {
                        Thread.sleep(100);
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
        }
    }

    private void handleConnection(Socket socket) {
        try {
            socket.setTcpNoDelay(true);
            socket.setSoTimeout(10000);
            InputStream in = socket.getInputStream();
            OutputStream out = socket.getOutputStream();

            String headerBlock = readHeaders(in);
            if (headerBlock == null || headerBlock.isEmpty()) {
                socket.close();
                return;
            }

            String[] lines = headerBlock.split("\r\n");
            String[] requestParts = lines[0].split(" ");
            if (requestParts.length < 2) {
                writeHttpJson(out, 400, "Bad Request", "{\"error\":\"malformed request line\"}");
                socket.close();
                return;
            }
            String method = requestParts[0].toUpperCase(Locale.US);
            String fullPath = requestParts[1];
            int qIdx = fullPath.indexOf('?');
            String path = qIdx >= 0 ? fullPath.substring(0, qIdx) : fullPath;
            String query = qIdx >= 0 ? fullPath.substring(qIdx + 1) : "";

            Map<String, String> headers = new HashMap<>();
            for (int i = 1; i < lines.length; i++) {
                int colon = lines[i].indexOf(':');
                if (colon > 0) {
                    String k = lines[i].substring(0, colon).trim().toLowerCase(Locale.US);
                    String v = lines[i].substring(colon + 1).trim();
                    headers.put(k, v);
                }
            }

            if (!isAuthorizedHeaders(headers, authTokenBytes)) {
                writeHttpJson(out, 401, "Unauthorized", "{\"ok\":false,\"error\":\"unauthorized\"}");
                socket.close();
                return;
            }

            if ("GET".equals(method) && "/events".equals(path)
                    && "websocket".equalsIgnoreCase(headers.get("upgrade"))) {
                handleWebSocket(socket, in, out, headers);
                return;
            }

            int contentLength = 0;
            if (headers.containsKey("content-length")) {
                try {
                    contentLength = Integer.parseInt(headers.get("content-length"));
                } catch (NumberFormatException ignored) {
                }
            }
            String body = "";
            if (contentLength > 0 && contentLength <= 1024 * 1024) {
                byte[] bodyBytes = readExactly(in, contentLength);
                body = new String(bodyBytes, StandardCharsets.UTF_8);
            }

            routeHttp(out, method, path, query, body);
            socket.close();
        } catch (Exception e) {
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }

    private void routeHttp(OutputStream out, String method, String path, String query, String body) throws IOException {
        if ("GET".equals(method) && "/health".equals(path)) {
            String healthJson = inspector != null
                    ? inspector.buildHealthJson(telecom, audioEngine)
                    : "{\"status\":\"ok\"}";
            writeHttpJson(out, 200, "OK", healthJson);
            return;
        }
        if ("GET".equals(method) && "/call/state".equals(path)) {
            String stateJson = telecom != null
                    ? telecom.getCurrentStateJson()
                    : "{\"event\":\"call_state\",\"state\":\"IDLE\"}";
            writeHttpJson(out, 200, "OK", stateJson);
            return;
        }
        if ("GET".equals(method) && "/audio/probe".equals(path)) {
            writeHttpJson(out, 200, "OK", audioEngine.probeAudioInitialization());
            return;
        }
        if ("POST".equals(method) && "/call/dial".equals(path)) {
            String number = JsonUtil.extractString(body, "number");
            writeHttpJson(out, 200, "OK", telecom.dial(number));
            return;
        }
        if ("POST".equals(method) && "/call/answer".equals(path)) {
            writeHttpJson(out, 200, "OK", telecom.answer());
            return;
        }
        if ("POST".equals(method) && ("/call/hangup".equals(path) || "/call/reject".equals(path))) {
            writeHttpJson(out, 200, "OK", telecom.hangup());
            return;
        }
        if ("POST".equals(method) && "/call/mute".equals(path)) {
            Boolean muted = JsonUtil.extractBoolean(body, "muted");
            if (muted == null) {
                writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"error\":\"muted boolean required\"}");
                return;
            }
            writeHttpJson(out, 200, "OK", telecom.setMute(muted));
            return;
        }
        if ("POST".equals(method) && "/audio/flush_uplink".equals(path)) {
            boolean flushed = audioEngine.flushUplink();
            writeHttpJson(out, 200, "OK", "{\"ok\":true,\"flushed\":" + flushed + "}");
            return;
        }
        if ("POST".equals(method) && "/audio/params".equals(path)) {
            handleAudioParams(out, body);
            return;
        }
        if ("POST".equals(method) && "/audio/test_tone".equals(path)) {
            handleAudioTestTone(out, body);
            return;
        }
        if ("POST".equals(method) && "/sms/send".equals(path)) {
            handleSmsSend(out, body);
            return;
        }
        if ("GET".equals(method) && "/sms/status".equals(path)) {
            handleSmsStatus(out);
            return;
        }
        if ("GET".equals(method) && "/sms/inbox".equals(path)) {
            handleSmsInbox(out, query);
            return;
        }
        writeHttpJson(out, 404, "Not Found", "{\"error\":\"not found\",\"path\":" + JsonUtil.quote(path) + "}");
    }

    private void handleSmsSend(OutputStream out, String body) throws IOException {
        if (smsController == null) {
            writeHttpJson(out, 503, "Service Unavailable", "{\"ok\":false,\"parts\":0,\"error\":\"sms controller unavailable\"}");
            return;
        }
        String trimmed = body != null ? body.trim() : "";
        if (trimmed.isEmpty() || !trimmed.startsWith("{")) {
            writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"parts\":0,\"error\":\"invalid JSON object\"}");
            return;
        }
        String phoneNumber = JsonUtil.extractString(trimmed, "phone_number");
        if (phoneNumber == null || phoneNumber.trim().isEmpty()) {
            phoneNumber = JsonUtil.extractString(trimmed, "number");
        }
        String text = JsonUtil.extractString(trimmed, "text");
        if (phoneNumber == null || phoneNumber.trim().isEmpty() || text == null || text.trim().isEmpty()) {
            writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"parts\":0,\"error\":\"phone_number and text are required\"}");
            return;
        }
        writeHttpJson(out, 200, "OK", smsController.sendSms(phoneNumber, text));
    }

    private void handleSmsStatus(OutputStream out) throws IOException {
        if (smsController == null) {
            writeHttpJson(
                    out,
                    503,
                    "Service Unavailable",
                    "{\"ok\":false,\"telephony_service_manager_ready\":false,\"isms_binder_ready\":false,"
                            + "\"imms_binder_ready\":false,\"lms_ready\":false,"
                            + "\"sms_max_korean_bytes\":80,\"lms_max_korean_bytes\":2000,"
                            + "\"default_sms_sub_id\":-1,\"last_seen_id\":-1,"
                            + "\"last_seen_rcs_id\":-1,\"rcs_available\":false,\"last_seen_mms_id\":-1,"
                            + "\"send_methods\":[],"
                            + "\"error\":\"sms controller unavailable\"}");
            return;
        }
        writeHttpJson(out, 200, "OK", smsController.getStatusJson());
    }

    private void handleSmsInbox(OutputStream out, String query) throws IOException {
        if (smsController == null) {
            writeHttpJson(out, 503, "Service Unavailable", "{\"ok\":false,\"messages\":[],\"error\":\"sms controller unavailable\"}");
            return;
        }
        Map<String, String> params = parseQueryParams(query);
        long sinceId = 0L;
        int limit = 20;
        String rawSince = params.get("since_id");
        if (rawSince != null && !rawSince.isEmpty()) {
            try {
                sinceId = Long.parseLong(rawSince);
            } catch (NumberFormatException ignored) {
                writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"messages\":[],\"error\":\"since_id must be an integer\"}");
                return;
            }
        }
        String rawLimit = params.get("limit");
        if (rawLimit != null && !rawLimit.isEmpty()) {
            try {
                limit = Integer.parseInt(rawLimit);
            } catch (NumberFormatException ignored) {
                writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"messages\":[],\"error\":\"limit must be an integer\"}");
                return;
            }
        }
        writeHttpJson(out, 200, "OK", smsController.getInboxJson(sinceId, limit));
    }

    private static Map<String, String> parseQueryParams(String query) {
        Map<String, String> params = new HashMap<>();
        if (query == null || query.isEmpty()) {
            return params;
        }
        String[] pairs = query.split("&");
        for (int i = 0; i < pairs.length; i++) {
            String pair = pairs[i];
            if (pair.isEmpty()) {
                continue;
            }
            int eq = pair.indexOf('=');
            String rawKey = eq >= 0 ? pair.substring(0, eq) : pair;
            String rawVal = eq >= 0 ? pair.substring(eq + 1) : "";
            try {
                String k = URLDecoder.decode(rawKey, StandardCharsets.UTF_8.name());
                String v = URLDecoder.decode(rawVal, StandardCharsets.UTF_8.name());
                params.put(k, v);
            } catch (Exception ignored) {
                params.put(rawKey, rawVal);
            }
        }
        return params;
    }

    private void handleAudioParams(OutputStream out, String body) throws IOException {
        String trimmed = body != null ? body.trim() : "";
        if (!trimmed.isEmpty() && !trimmed.startsWith("{")) {
            writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"error\":\"invalid JSON object\"}");
            return;
        }

        TelephonyAudioEngine.AudioParamsRequest req = new TelephonyAudioEngine.AudioParamsRequest();

        if (JsonUtil.hasKey(trimmed, "samsung_uplink_mode")) {
            String mode = JsonUtil.extractString(trimmed, "samsung_uplink_mode");
            if (!TelephonyAudioEngine.isValidSamsungUplinkMode(mode)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"samsung_uplink_mode must be translation_tx_mute, screen_call, or plain\"}");
                return;
            }
            req.samsungUplinkMode = mode;
        }

        if (JsonUtil.hasKey(trimmed, "l_voice_tx_control_mode")) {
            Integer txMode = JsonUtil.extractIntFlexible(trimmed, "l_voice_tx_control_mode");
            if (txMode == null || (txMode != 0 && txMode != 1)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"l_voice_tx_control_mode must be 0 or 1\"}");
                return;
            }
            req.voiceTxControlMode = txMode;
        }

        if (JsonUtil.hasKey(trimmed, "l_voice_rx_control_mode")) {
            Integer rxMode = JsonUtil.extractIntFlexible(trimmed, "l_voice_rx_control_mode");
            if (rxMode == null || (rxMode != 0 && rxMode != 1)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"l_voice_rx_control_mode must be 0 or 1\"}");
                return;
            }
            req.voiceRxControlMode = rxMode;
        }

        if (JsonUtil.hasKey(trimmed, "l_call_translation_mode")) {
            Boolean transOn = parseOnOffParam(trimmed, "l_call_translation_mode");
            if (transOn == null) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"l_call_translation_mode must be boolean or 'on'/'off'\"}");
                return;
            }
            req.callTranslationMode = transOn;
        }

        if (JsonUtil.hasKey(trimmed, "l_screen_call")) {
            Boolean screenCallOn = parseOnOffParam(trimmed, "l_screen_call");
            if (screenCallOn == null) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"l_screen_call must be boolean or 'on'/'off'\"}");
                return;
            }
            req.screenCall = screenCallOn;
        }

        if (JsonUtil.hasKey(trimmed, "mic_mute")) {
            Boolean micMute = JsonUtil.extractBoolean(trimmed, "mic_mute");
            if (micMute == null) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"mic_mute must be a boolean\"}");
                return;
            }
            req.micMute = micMute;
        }

        if (JsonUtil.hasKey(trimmed, "downlink_channel_mode")) {
            String chMode = JsonUtil.extractString(trimmed, "downlink_channel_mode");
            if (!TelephonyAudioEngine.isValidDownlinkChannelMode(chMode)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"downlink_channel_mode must be auto_rx, left, right, or mix\"}");
                return;
            }
            req.downlinkChannelMode = chMode;
        }

        if (JsonUtil.hasKey(trimmed, "downlink_echo_suppress_mode")) {
            String echoMode = JsonUtil.extractString(trimmed, "downlink_echo_suppress_mode");
            if (!TelephonyAudioEngine.isValidDownlinkEchoSuppressMode(echoMode)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"downlink_echo_suppress_mode must be mute_during_uplink, attenuate, or off\"}");
                return;
            }
            req.downlinkEchoSuppressMode = echoMode;
        }

        if (JsonUtil.hasKey(trimmed, "echo_gate_hangover_ms")) {
            Integer hangoverMs = JsonUtil.extractInt(trimmed, "echo_gate_hangover_ms");
            if (!TelephonyAudioEngine.isValidEchoGateHangoverMs(hangoverMs)) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"echo_gate_hangover_ms must be an integer in [0, 1000]\"}");
                return;
            }
            req.echoGateHangoverMs = hangoverMs;
        }

        TelephonyAudioEngine.HttpJsonResponse res = audioEngine.applyAudioParams(telecom, req);
        writeHttpJson(out, res.statusCode, res.reason, res.body);
    }

    private void handleAudioTestTone(OutputStream out, String body) throws IOException {
        String trimmed = body != null ? body.trim() : "";
        if (!trimmed.isEmpty() && !trimmed.startsWith("{")) {
            writeHttpJson(out, 400, "Bad Request", "{\"ok\":false,\"error\":\"invalid JSON object\"}");
            return;
        }

        int freqHz = 440;
        int durationMs = 1500;
        double amplitude = 0.35;
        boolean allowProbeMode = false;

        if (JsonUtil.hasKey(trimmed, "freq_hz")) {
            Integer val = JsonUtil.extractInt(trimmed, "freq_hz");
            if (val == null || val < 100 || val > 4000) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"freq_hz must be an integer in [100, 4000]\"}");
                return;
            }
            freqHz = val;
        }

        if (JsonUtil.hasKey(trimmed, "duration_ms")) {
            Integer val = JsonUtil.extractInt(trimmed, "duration_ms");
            if (val == null || val < 100 || val > 5000) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"duration_ms must be an integer in [100, 5000]\"}");
                return;
            }
            durationMs = val;
        }

        if (JsonUtil.hasKey(trimmed, "amplitude")) {
            Double val = JsonUtil.extractDouble(trimmed, "amplitude");
            if (val == null || val < 0.01 || val > 0.95) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"amplitude must be a number in [0.01, 0.95]\"}");
                return;
            }
            amplitude = val;
        }

        if (JsonUtil.hasKey(trimmed, "allow_probe_mode")) {
            Boolean val = JsonUtil.extractBoolean(trimmed, "allow_probe_mode");
            if (val == null) {
                writeHttpJson(
                        out,
                        400,
                        "Bad Request",
                        "{\"ok\":false,\"error\":\"allow_probe_mode must be a boolean\"}");
                return;
            }
            allowProbeMode = val;
        }

        TelephonyAudioEngine.HttpJsonResponse res =
                audioEngine.playTestTone(freqHz, durationMs, amplitude, allowProbeMode);
        writeHttpJson(out, res.statusCode, res.reason, res.body);
    }

    private static Boolean parseOnOffParam(String json, String key) {
        Boolean boolVal = JsonUtil.extractBoolean(json, key);
        if (boolVal != null) {
            return boolVal;
        }
        String strVal = JsonUtil.extractString(json, key);
        if (strVal == null) {
            return null;
        }
        if ("on".equalsIgnoreCase(strVal.trim())) {
            return Boolean.TRUE;
        }
        if ("off".equalsIgnoreCase(strVal.trim())) {
            return Boolean.FALSE;
        }
        return null;
    }

    private void handleWebSocket(
            Socket socket,
            InputStream in,
            OutputStream out,
            Map<String, String> headers) throws Exception {
        String key = headers.get("sec-websocket-key");
        if (key == null || key.isEmpty()) {
            writeHttpJson(out, 400, "Bad Request", "{\"error\":\"missing Sec-WebSocket-Key\"}");
            socket.close();
            return;
        }
        MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
        byte[] digest = sha1.digest((key + WS_GUID).getBytes(StandardCharsets.US_ASCII));
        String accept = Base64.getEncoder().encodeToString(digest);

        String response = "HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: " + accept + "\r\n\r\n";
        out.write(response.getBytes(StandardCharsets.US_ASCII));
        out.flush();

        socket.setSoTimeout(0);
        WsSession session = new WsSession(socket, out);
        wsClients.add(session);
        String initialEvent = telecom != null
                ? telecom.buildEventJson("call_state")
                : "{\"event\":\"call_state\",\"state\":\"IDLE\"}";
        session.sendText(initialEvent);

        try {
            while (running.get() && !socket.isClosed()) {
                int b0 = in.read();
                if (b0 < 0) {
                    break;
                }
                int b1 = in.read();
                if (b1 < 0) {
                    break;
                }
                int opcode = b0 & 0x0F;
                boolean masked = (b1 & 0x80) != 0;
                long len = b1 & 0x7F;
                if (len == 126) {
                    int hi = in.read();
                    int lo = in.read();
                    if (hi < 0 || lo < 0) {
                        break;
                    }
                    len = ((hi & 0xFF) << 8) | (lo & 0xFF);
                } else if (len == 127) {
                    byte[] ext = readExactly(in, 8);
                    len = 0;
                    for (int i = 0; i < 8; i++) {
                        len = (len << 8) | (ext[i] & 0xFF);
                    }
                }
                if (len < 0 || len > 1024 * 1024) {
                    break;
                }
                byte[] maskKey = masked ? readExactly(in, 4) : null;
                byte[] payload = readExactly(in, (int) len);
                if (masked && maskKey != null) {
                    for (int i = 0; i < payload.length; i++) {
                        payload[i] ^= maskKey[i % 4];
                    }
                }
                if (opcode == 0x8) { // Close
                    session.sendFrame(0x8, new byte[0]);
                    break;
                } else if (opcode == 0x9) { // Ping -> Pong
                    session.sendFrame(0xA, payload);
                }
            }
        } catch (IOException ignored) {
        } finally {
            wsClients.remove(session);
            session.close();
        }
    }

    private static String readHeaders(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int state = 0;
        while (buf.size() < 16384) {
            int b = in.read();
            if (b < 0) {
                return buf.size() == 0 ? null : buf.toString(StandardCharsets.US_ASCII.name());
            }
            buf.write(b);
            if (state == 0 && b == '\r') {
                state = 1;
            } else if (state == 1 && b == '\n') {
                state = 2;
            } else if (state == 2 && b == '\r') {
                state = 3;
            } else if (state == 3 && b == '\n') {
                break;
            } else {
                state = (b == '\r') ? 1 : 0;
            }
        }
        return buf.toString(StandardCharsets.US_ASCII.name());
    }

    private static byte[] readExactly(InputStream in, int length) throws IOException {
        byte[] data = new byte[length];
        int offset = 0;
        while (offset < length) {
            int n = in.read(data, offset, length - offset);
            if (n < 0) {
                throw new EOFException("Unexpected EOF");
            }
            offset += n;
        }
        return data;
    }

    private static void writeHttpJson(OutputStream out, int code, String reason, String json) throws IOException {
        byte[] body = json.getBytes(StandardCharsets.UTF_8);
        String headers = "HTTP/1.1 " + code + " " + reason + "\r\n"
                + "Content-Type: application/json; charset=utf-8\r\n"
                + "Content-Length: " + body.length + "\r\n"
                + "Connection: close\r\n\r\n";
        out.write(headers.getBytes(StandardCharsets.US_ASCII));
        out.write(body);
        out.flush();
    }

    private static final class WsSession {
        private final Socket socket;
        private final OutputStream out;
        private final Object writeLock = new Object();

        WsSession(Socket socket, OutputStream out) {
            this.socket = socket;
            this.out = out;
        }

        boolean sendText(String text) {
            return sendFrame(0x1, text.getBytes(StandardCharsets.UTF_8));
        }

        boolean sendFrame(int opcode, byte[] payload) {
            synchronized (writeLock) {
                try {
                    out.write(0x80 | (opcode & 0x0F));
                    int len = payload.length;
                    if (len <= 125) {
                        out.write(len);
                    } else if (len <= 65535) {
                        out.write(126);
                        out.write((len >> 8) & 0xFF);
                        out.write(len & 0xFF);
                    } else {
                        out.write(127);
                        for (int i = 7; i >= 0; i--) {
                            out.write((int) (((long) len >> (8 * i)) & 0xFF));
                        }
                    }
                    if (len > 0) {
                        out.write(payload);
                    }
                    out.flush();
                    return true;
                } catch (IOException e) {
                    return false;
                }
            }
        }

        void close() {
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }
}
