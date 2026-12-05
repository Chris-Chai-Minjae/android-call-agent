package com.flip4.bridge;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.concurrent.atomic.AtomicBoolean;

public final class AudioStreamServer implements TelephonyAudioEngine.DownlinkSink {

    public static final byte TYPE_PCM_DOWNLINK = 0x01;
    public static final byte TYPE_PCM_UPLINK = 0x02;
    public static final byte TYPE_CTRL_FLUSH_UPLINK = 0x03;
    public static final byte TYPE_CTRL_START_STREAM = 0x04;
    public static final byte TYPE_CTRL_STOP_STREAM = 0x05;
    public static final byte TYPE_CTRL_PING = 0x06;
    public static final byte TYPE_EVENT_STATUS = 0x07;
    public static final byte TYPE_CTRL_AUTH = 0x08;

    private static final int MAX_PAYLOAD_BYTES = 1024 * 1024;
    private static final int AUTH_TIMEOUT_MS = 5000;
    private static final int MAX_AUTH_TOKEN_BYTES = 4096;

    private final String bindHost;
    private final int port;
    private final byte[] authTokenBytes;
    private final TelephonyAudioEngine audioEngine;
    private final AtomicBoolean running = new AtomicBoolean(false);
    private final Object clientWriteLock = new Object();

    private volatile ServerSocket serverSocket;
    private volatile Socket activeClient;
    private volatile DataOutputStream activeOut;

    public AudioStreamServer(int port, TelephonyAudioEngine audioEngine) {
        this("127.0.0.1", port, "", audioEngine);
    }

    public AudioStreamServer(
            String bindHost,
            int port,
            String authToken,
            TelephonyAudioEngine audioEngine) {
        String cleanHost = bindHost == null ? "" : bindHost.trim();
        this.bindHost = cleanHost.isEmpty() ? "127.0.0.1" : cleanHost;
        this.port = port;
        String cleanToken = authToken == null ? "" : authToken.trim();
        this.authTokenBytes = cleanToken.isEmpty() ? null : cleanToken.getBytes(StandardCharsets.UTF_8);
        this.audioEngine = audioEngine;
    }

    public int getLocalPort() {
        ServerSocket ss = serverSocket;
        return ss != null ? ss.getLocalPort() : port;
    }

    public void start() throws IOException {
        if (!running.compareAndSet(false, true)) {
            return;
        }
        serverSocket = new ServerSocket(port, 8, InetAddress.getByName(bindHost));
        Thread acceptThread = new Thread(this::acceptLoop, "flip4-audio-accept");
        acceptThread.setDaemon(true);
        acceptThread.start();
    }

    public void stop() {
        running.set(false);
        closeActiveClient();
        ServerSocket ss = serverSocket;
        serverSocket = null;
        if (ss != null) {
            try {
                ss.close();
            } catch (IOException ignored) {
            }
        }
    }

    private void acceptLoop() {
        while (running.get()) {
            try {
                Socket client = serverSocket.accept();
                client.setTcpNoDelay(true);
                handleClient(client);
            } catch (IOException e) {
                if (running.get()) {
                    try {
                        Thread.sleep(200);
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
        }
    }

    private void handleClient(Socket client) {
        boolean authenticated = (authTokenBytes == null || authTokenBytes.length == 0);
        try {
            DataInputStream in = new DataInputStream(new BufferedInputStream(client.getInputStream(), 16384));
            if (!authenticated) {
                client.setSoTimeout(AUTH_TIMEOUT_MS);
                byte authType = in.readByte();
                int authLen = in.readInt();
                if (authType != TYPE_CTRL_AUTH || authLen <= 0 || authLen > MAX_AUTH_TOKEN_BYTES) {
                    return;
                }
                byte[] tokenBytes = new byte[authLen];
                in.readFully(tokenBytes);
                if (!MessageDigest.isEqual(tokenBytes, authTokenBytes)) {
                    return;
                }
                client.setSoTimeout(0);
                authenticated = true;
            }

            closeActiveClient();
            activeClient = client;
            synchronized (clientWriteLock) {
                activeOut = new DataOutputStream(new BufferedOutputStream(client.getOutputStream(), 16384));
            }
            String initialStatus = audioEngine != null ? audioEngine.getStatusJson() : "{\"streaming\":false}";
            sendFrame(TYPE_EVENT_STATUS, initialStatus.getBytes(StandardCharsets.UTF_8));

            TelephonyAudioEngine.DownlinkSink sink = this;

            while (running.get() && !client.isClosed()) {
                byte type;
                try {
                    type = in.readByte();
                } catch (EOFException eof) {
                    break;
                }
                int length = in.readInt();
                if (length < 0 || length > MAX_PAYLOAD_BYTES) {
                    break;
                }
                byte[] payload = new byte[length];
                if (length > 0) {
                    in.readFully(payload);
                }

                switch (type) {
                    case TYPE_PCM_UPLINK:
                        if (audioEngine != null) {
                            audioEngine.writeUplinkPcm(payload, 0, payload.length);
                        }
                        break;
                    case TYPE_CTRL_FLUSH_UPLINK:
                        if (audioEngine != null) {
                            audioEngine.flushUplink();
                            sendFrame(TYPE_EVENT_STATUS, audioEngine.getStatusJson().getBytes(StandardCharsets.UTF_8));
                        }
                        break;
                    case TYPE_CTRL_START_STREAM:
                        if (audioEngine != null) {
                            audioEngine.startStreaming(sink);
                            sendFrame(TYPE_EVENT_STATUS, audioEngine.getStatusJson().getBytes(StandardCharsets.UTF_8));
                        }
                        break;
                    case TYPE_CTRL_STOP_STREAM:
                        if (audioEngine != null) {
                            audioEngine.stopStreaming();
                            sendFrame(TYPE_EVENT_STATUS, audioEngine.getStatusJson().getBytes(StandardCharsets.UTF_8));
                        }
                        break;
                    case TYPE_CTRL_PING:
                        sendFrame(TYPE_CTRL_PING, payload, 0, payload.length);
                        break;
                    case TYPE_CTRL_AUTH:
                        break;
                    default:
                        break;
                }
            }
        } catch (IOException ignored) {
        } finally {
            if (authenticated) {
                if (audioEngine != null) {
                    audioEngine.stopStreaming();
                }
                if (activeClient == client) {
                    closeActiveClient();
                } else {
                    closeQuietly(client);
                }
            } else {
                closeQuietly(client);
            }
        }
    }

    private static void closeQuietly(Socket socket) {
        if (socket != null) {
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }

    @Override
    public void onDownlinkPcm(byte[] data, int length) {
        sendFrame(TYPE_PCM_DOWNLINK, data, 0, length);
    }

    @Override
    public void onAudioStatusChanged(String statusJson) {
        byte[] payload = statusJson.getBytes(StandardCharsets.UTF_8);
        sendFrame(TYPE_EVENT_STATUS, payload, 0, payload.length);
    }

    private void sendFrame(byte type, byte[] payload) {
        sendFrame(type, payload, 0, payload.length);
    }

    private void sendFrame(byte type, byte[] payload, int offset, int length) {
        synchronized (clientWriteLock) {
            DataOutputStream out = activeOut;
            if (out == null) {
                return;
            }
            try {
                out.writeByte(type);
                out.writeInt(length);
                if (length > 0) {
                    out.write(payload, offset, length);
                }
                out.flush();
            } catch (IOException e) {
                closeActiveClient();
            }
        }
    }

    private void closeActiveClient() {
        synchronized (clientWriteLock) {
            activeOut = null;
            Socket client = activeClient;
            activeClient = null;
            if (client != null) {
                try {
                    client.close();
                } catch (IOException ignored) {
                }
            }
        }
    }
}
