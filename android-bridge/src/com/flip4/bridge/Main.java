package com.flip4.bridge;

import android.content.Context;
import android.media.AudioManager;
import android.os.Looper;

import java.io.IOException;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

public final class Main {

    private Main() {}

    public static String readAuthTokenFile(String path) throws IOException {
        if (path == null || path.trim().isEmpty()) {
            throw new IOException("auth token file path is empty");
        }
        byte[] raw = Files.readAllBytes(Paths.get(path.trim()));
        String token = new String(raw, StandardCharsets.UTF_8).trim();
        if (token.isEmpty()) {
            throw new IOException("auth token file is empty: " + path);
        }
        return token;
    }

    public static void main(String[] args) throws Exception {
        int controlPort = 18765;
        int audioPort = 18766;
        String bindHost = "127.0.0.1";
        String authToken = "";
        String authTokenFile = "";
        boolean verifyLmsLocal = false;

        for (int i = 0; i < args.length; i++) {
            if ("--control-port".equals(args[i]) && i + 1 < args.length) {
                controlPort = Integer.parseInt(args[++i]);
            } else if ("--audio-port".equals(args[i]) && i + 1 < args.length) {
                audioPort = Integer.parseInt(args[++i]);
            } else if ("--bind-host".equals(args[i]) && i + 1 < args.length) {
                String candidate = args[++i].trim();
                if (!candidate.isEmpty()) {
                    bindHost = candidate;
                }
            } else if ("--auth-token".equals(args[i]) && i + 1 < args.length) {
                authToken = args[++i].trim();
            } else if ("--auth-token-file".equals(args[i]) && i + 1 < args.length) {
                authTokenFile = args[++i].trim();
            } else if ("--verify-lms-local".equals(args[i])) {
                verifyLmsLocal = true;
            }
        }

        if (!authTokenFile.isEmpty()) {
            try {
                authToken = readAuthTokenFile(authTokenFile);
            } catch (IOException e) {
                System.err.println("ERROR: Failed to read auth token file (" + authTokenFile + "): " + e.getMessage());
                System.exit(1);
                return;
            }
        }

        if (Looper.myLooper() == null) {
            Looper.prepareMainLooper();
        }

        SmsController.ensureTelephonyServiceManagerInitialized();
        Context context = obtainSystemContext();
        if (verifyLmsLocal) {
            String result = SmsController.verifyLocalLmsPipeline(context);
            System.out.println(result);
            System.out.flush();
            System.exit(result.contains("\"ok\":true") ? 0 : 1);
            return;
        }
        AudioManager audioManager = context != null
                ? (AudioManager) context.getSystemService(Context.AUDIO_SERVICE)
                : null;

        DeviceInspector inspector = new DeviceInspector(context, audioManager);
        TelephonyAudioEngine audioEngine = new TelephonyAudioEngine(context, audioManager, inspector);
        TelecomController telecom = new TelecomController(context, audioManager, audioEngine);
        SmsController smsController = new SmsController(context, telecom);
        AudioStreamServer audioServer = new AudioStreamServer(bindHost, audioPort, authToken, audioEngine);
        ControlServer controlServer = new ControlServer(
                bindHost, controlPort, authToken, inspector, telecom, audioEngine, smsController);

        Runtime.getRuntime().addShutdownHook(
                new Thread(new ShutdownTask(controlServer, audioServer, smsController, telecom, audioEngine), "flip4-shutdown"));

        telecom.start();
        smsController.start();
        audioServer.start();
        controlServer.start();

        System.out.println("flip4-bridge ready: control=" + bindHost + ":" + controlPort
                + " audio=" + bindHost + ":" + audioPort
                + " auth=" + (authToken.isEmpty() ? "disabled" : "enabled")
                + " context=" + (context != null ? context.getPackageName() : "null"));
        System.out.flush();

        Looper.loop();
    }

    private static final class ShutdownTask implements Runnable {
        private final ControlServer controlServer;
        private final AudioStreamServer audioServer;
        private final SmsController smsController;
        private final TelecomController telecom;
        private final TelephonyAudioEngine audioEngine;

        ShutdownTask(
                ControlServer controlServer,
                AudioStreamServer audioServer,
                SmsController smsController,
                TelecomController telecom,
                TelephonyAudioEngine audioEngine) {
            this.controlServer = controlServer;
            this.audioServer = audioServer;
            this.smsController = smsController;
            this.telecom = telecom;
            this.audioEngine = audioEngine;
        }

        @Override
        public void run() {
            controlServer.stop();
            audioServer.stop();
            smsController.stop();
            telecom.stop();
            audioEngine.stopStreaming();
        }
    }

    private static Context obtainSystemContext() {
        try {
            Class<?> atClass = Class.forName("android.app.ActivityThread");
            Method systemMain = atClass.getMethod("systemMain");
            Object thread = systemMain.invoke(null);
            if (thread != null) {
                Method getSystemContext = atClass.getMethod("getSystemContext");
                Object ctx = getSystemContext.invoke(thread);
                if (ctx instanceof Context) {
                    return (Context) ctx;
                }
            }
        } catch (Throwable t) {
            System.err.println("ActivityThread.systemMain() failed: " + t);
        }
        try {
            Class<?> atClass = Class.forName("android.app.ActivityThread");
            Method currentAT = atClass.getMethod("currentActivityThread");
            Object thread = currentAT.invoke(null);
            if (thread != null) {
                Method getSystemContext = atClass.getMethod("getSystemContext");
                Object ctx = getSystemContext.invoke(thread);
                if (ctx instanceof Context) {
                    return (Context) ctx;
                }
            }
        } catch (Throwable ignored) {
        }
        return null;
    }
}
