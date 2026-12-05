package com.flip4.bridge;

import android.content.ContentResolver;
import android.content.Context;
import android.database.Cursor;
import android.media.AudioManager;
import android.net.Uri;
import android.os.Bundle;
import android.os.IBinder;
import android.provider.ContactsContract;
import android.telecom.TelecomManager;

import java.lang.reflect.Method;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class TelecomController {

    public interface StateListener {
        void onCallStateChanged(String eventJson);
    }

    private final Context context;
    private final AudioManager audioManager;
    private final TelephonyAudioEngine audioEngine;
    private final List<StateListener> listeners = new CopyOnWriteArrayList<>();
    private final ScheduledExecutorService poller = Executors.newSingleThreadScheduledExecutor(r -> {
        Thread t = new Thread(r, "flip4-telecom-poller");
        t.setDaemon(true);
        return t;
    });

    private volatile String currentState = "IDLE";
    private volatile String currentNumber = "";
    private volatile String currentContactName = "";
    private volatile String currentDirection = "unknown";
    private volatile String currentCallId = "";
    private volatile boolean currentMuted = false;
    private volatile long lastChangedMs = System.currentTimeMillis();
    private volatile String cachedLookupNumber = "";
    private volatile String cachedLookupName = "";

    public TelecomController(Context context, AudioManager audioManager, TelephonyAudioEngine audioEngine) {
        this.context = context;
        this.audioManager = audioManager;
        this.audioEngine = audioEngine;
    }

    public void start() {
        pollOnce();
        poller.scheduleWithFixedDelay(this::pollOnce, 250, 250, TimeUnit.MILLISECONDS);
    }

    public void stop() {
        poller.shutdownNow();
    }

    public void addListener(StateListener listener) {
        listeners.add(listener);
    }

    public void removeListener(StateListener listener) {
        listeners.remove(listener);
    }

    public void pollOnce() {
        try {
            String telecomDump = DeviceInspector.exec(2000, "dumpsys", "telecom");
            String regDump = DeviceInspector.exec(2000, "dumpsys", "telephony.registry");
            String phone0 = DeviceInspector.extractPhone0Section(regDump);

            int regCallState = DeviceInspector.parseFirstInt(phone0, "mCallState=", 0);
            int regRingingState = DeviceInspector.parseFirstInt(phone0, "mRingingCallState=", 0);
            int regFgState = DeviceInspector.parseFirstInt(phone0, "mForegroundCallState=", 0);
            String regIncomingNum = parseCleanValue(phone0, "mCallIncomingNumber=");

            String mCallsBlock = extractMCallsBlock(telecomDump);
            String nextState = inferState(mCallsBlock, regCallState, regRingingState, regFgState, currentState);
            String number = extractPhoneNumber(mCallsBlock, regIncomingNum);
            String direction = inferDirection(mCallsBlock, nextState, currentDirection);
            boolean muted = audioManager != null && audioManager.isMicrophoneMute();

            String contactName = "";
            if ("IDLE".equals(nextState)) {
                if ("ACTIVE".equals(currentState) || "RINGING".equals(currentState) || "DIALING".equals(currentState)) {
                    // Emit transient DISCONNECTED notice before settling IDLE
                    emitTransition("DISCONNECTED", currentNumber, currentContactName, currentDirection, currentCallId, muted);
                    audioEngine.onCallEnded();
                }
                number = "";
                direction = "unknown";
            } else {
                boolean preservedNumber = false;
                if (isMaskedOrEmptyNumber(number) && !isMaskedOrEmptyNumber(currentNumber)) {
                    number = currentNumber;
                    contactName = currentContactName;
                    preservedNumber = true;
                } else if (number.isEmpty() && !currentNumber.isEmpty()) {
                    number = currentNumber;
                    contactName = currentContactName;
                    preservedNumber = true;
                }

                if (!isMaskedOrEmptyNumber(number)) {
                    if (!preservedNumber || contactName.isEmpty()) {
                        String resolved = resolveContactName(number);
                        if (!resolved.isEmpty() || !preservedNumber) {
                            contactName = resolved;
                        }
                    }
                } else {
                    contactName = currentContactName;
                }
            }

            boolean stateChanged = !nextState.equals(currentState)
                    || !number.equals(currentNumber)
                    || !direction.equals(currentDirection)
                    || muted != currentMuted;

            if (stateChanged) {
                if ("IDLE".equals(currentState) && !"IDLE".equals(nextState)) {
                    currentCallId = "call-" + UUID.randomUUID().toString().substring(0, 8);
                } else if ("IDLE".equals(nextState)) {
                    currentCallId = "";
                }
                currentState = nextState;
                currentNumber = number;
                currentContactName = contactName;
                currentDirection = direction;
                currentMuted = muted;
                lastChangedMs = System.currentTimeMillis();

                if ("ACTIVE".equals(nextState)) {
                    audioEngine.onCallActive();
                }
                String json = buildEventJson("call_state");
                for (StateListener listener : listeners) {
                    try {
                        listener.onCallStateChanged(json);
                    } catch (Throwable ignored) {
                    }
                }
            }
        } catch (Throwable ignored) {
        }
    }

    private void emitTransition(
            String state,
            String number,
            String contactName,
            String direction,
            String callId,
            boolean muted) {
        long now = System.currentTimeMillis();
        String json = "{"
                + "\"event\":\"call_state\","
                + "\"state\":" + JsonUtil.quote(state) + ','
                + "\"number\":" + JsonUtil.quote(number) + ','
                + "\"contact_name\":" + JsonUtil.quote(contactName) + ','
                + "\"direction\":" + JsonUtil.quote(direction) + ','
                + "\"call_id\":" + JsonUtil.quote(callId) + ','
                + "\"muted\":" + muted + ','
                + "\"timestamp_ms\":" + now
                + "}";
        for (StateListener listener : listeners) {
            try {
                listener.onCallStateChanged(json);
            } catch (Throwable ignored) {
            }
        }
    }

    private static String extractMCallsBlock(String telecomDump) {
        if (telecomDump == null) {
            return "";
        }
        int start = telecomDump.indexOf("mCalls:");
        if (start < 0) {
            return "";
        }
        int end = telecomDump.indexOf("mCallAudioManager:", start);
        if (end < 0) {
            end = Math.min(telecomDump.length(), start + 2000);
        }
        return telecomDump.substring(start, end);
    }

    private static String inferState(
            String mCallsBlock,
            int regCallState,
            int regRingingState,
            int regFgState,
            String prevState) {
        String upper = mCallsBlock.toUpperCase();
        if (upper.contains("STATE=RINGING") || upper.contains("RINGING") || regCallState == 1 || regRingingState > 0) {
            return "RINGING";
        }
        if (upper.contains("STATE=DIALING") || upper.contains("DIALING") || upper.contains("CONNECTING")
                || regFgState == 3 || regFgState == 4) {
            return "DIALING";
        }
        if (upper.contains("STATE=ACTIVE") || upper.contains("[ACTIVE") || regCallState == 2 || regFgState == 1) {
            return "ACTIVE";
        }
        if (upper.contains("DISCONNECTED") || upper.contains("DISCONNECTING")) {
            return "DISCONNECTED";
        }
        return "IDLE";
    }

    private static String extractPhoneNumber(String mCallsBlock, String regIncomingNum) {
        if (!isMaskedOrEmptyNumber(regIncomingNum)) {
            return regIncomingNum;
        }
        Matcher m = Pattern.compile("tel:([+0-9*#-]+)").matcher(mCallsBlock);
        if (m.find()) {
            return m.group(1);
        }
        return "";
    }

    private static String inferDirection(String mCallsBlock, String nextState, String prevDirection) {
        if ("IDLE".equals(nextState)) {
            return "unknown";
        }
        String upper = mCallsBlock.toUpperCase();
        if (upper.contains("INCOMING") || "RINGING".equals(nextState)) {
            return "inbound";
        }
        if (upper.contains("OUTGOING") || "DIALING".equals(nextState)) {
            return "outbound";
        }
        return prevDirection != null && !"unknown".equals(prevDirection) ? prevDirection : "unknown";
    }

    private static String parseCleanValue(String text, String prefix) {
        String val = DeviceInspector.parseLineValue(text, prefix);
        if (val == null || "null".equals(val)) {
            return "";
        }
        return val;
    }

    public static boolean isMaskedOrEmptyNumber(String s) {
        if (s == null || s.isEmpty()) {
            return true;
        }
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c >= '0' && c <= '9') {
                return false;
            }
        }
        return true;
    }

    public String resolveContactName(String number) {
        if (isMaskedOrEmptyNumber(number)) {
            return "";
        }
        if (number.equals(cachedLookupNumber)) {
            return cachedLookupName;
        }
        String name = "";
        if (context != null) {
            try {
                Uri uri = Uri.withAppendedPath(
                        ContactsContract.PhoneLookup.CONTENT_FILTER_URI,
                        Uri.encode(number));
                ContentResolver cr = context.getContentResolver();
                try (Cursor cursor = cr.query(
                        uri,
                        new String[] { ContactsContract.PhoneLookup.DISPLAY_NAME },
                        null,
                        null,
                        null)) {
                    if (cursor != null && cursor.moveToFirst()) {
                        String val = cursor.getString(0);
                        if (val != null) {
                            name = val;
                        }
                    }
                }
            } catch (Throwable ignored) {
            }
        }
        if (name.isEmpty()) {
            try {
                String encoded = URLEncoder.encode(number, StandardCharsets.UTF_8.name());
                String out = DeviceInspector.exec(
                        2000,
                        "content",
                        "query",
                        "--uri",
                        "content://com.android.contacts/phone_lookup/" + encoded,
                        "--projection",
                        "display_name");
                Matcher m = Pattern.compile("display_name=([^,\\n]+)").matcher(out);
                if (m.find()) {
                    String candidate = m.group(1).trim();
                    if (!"NULL".equalsIgnoreCase(candidate) && !"null".equalsIgnoreCase(candidate)) {
                        name = candidate;
                    }
                }
            } catch (Throwable ignored) {
            }
        }
        cachedLookupNumber = number;
        cachedLookupName = name;
        return name;
    }

    public String dial(String rawNumber) {
        if (rawNumber == null || rawNumber.trim().isEmpty()) {
            return "{\"ok\":false,\"error\":\"number is required\"}";
        }
        String sanitized = rawNumber.trim().replaceAll("[^0-9+*#,;]", "");
        if (sanitized.isEmpty()) {
            return "{\"ok\":false,\"error\":\"invalid phone number\"}";
        }

        // Try ITelecomService.placeCall via reflection
        try {
            Object service = getITelecomService();
            if (service != null) {
                Uri uri = Uri.fromParts("tel", sanitized, null);
                Bundle extras = new Bundle();
                for (Method m : service.getClass().getMethods()) {
                    if ("placeCall".equals(m.getName())) {
                        Class<?>[] params = m.getParameterTypes();
                        if (params.length == 4 && params[0] == Uri.class && params[1] == Bundle.class) {
                            m.invoke(service, uri, extras, "com.android.shell", null);
                            return "{\"ok\":true,\"method\":\"ITelecomService.placeCall\",\"number\":"
                                    + JsonUtil.quote(sanitized) + "}";
                        } else if (params.length == 3 && params[0] == Uri.class && params[1] == Bundle.class) {
                            m.invoke(service, uri, extras, "com.android.shell");
                            return "{\"ok\":true,\"method\":\"ITelecomService.placeCall\",\"number\":"
                                    + JsonUtil.quote(sanitized) + "}";
                        }
                    }
                }
            }
        } catch (Throwable ignored) {
        }

        String out = DeviceInspector.exec(
                4000,
                "am",
                "start",
                "-a",
                "android.intent.action.CALL",
                "-d",
                "tel:" + sanitized);
        boolean ok = !out.contains("Error") && !out.startsWith("ERROR:");
        return "{"
                + "\"ok\":" + ok + ','
                + "\"method\":\"am_start_action_call\","
                + "\"number\":" + JsonUtil.quote(sanitized) + ','
                + "\"output\":" + JsonUtil.quote(out.trim())
                + "}";
    }

    public String answer() {
        try {
            Object service = getITelecomService();
            if (service != null) {
                try {
                    Method m = service.getClass().getMethod("acceptRingingCall", String.class);
                    m.invoke(service, "com.android.shell");
                    return "{\"ok\":true,\"method\":\"ITelecomService.acceptRingingCall(pkg)\"}";
                } catch (NoSuchMethodException ignored) {
                    Method m = service.getClass().getMethod("acceptRingingCall");
                    m.invoke(service);
                    return "{\"ok\":true,\"method\":\"ITelecomService.acceptRingingCall()\"}";
                }
            }
        } catch (Throwable ignored) {
        }
        if (context != null) {
            try {
                TelecomManager tm = (TelecomManager) context.getSystemService(Context.TELECOM_SERVICE);
                if (tm != null) {
                    tm.acceptRingingCall();
                    return "{\"ok\":true,\"method\":\"TelecomManager.acceptRingingCall\"}";
                }
            } catch (Throwable ignored) {
            }
        }
        DeviceInspector.exec(2000, "input", "keyevent", "KEYCODE_CALL");
        return "{\"ok\":true,\"method\":\"input_keyevent_call\"}";
    }

    public String hangup() {
        try {
            Object service = getITelecomService();
            if (service != null) {
                try {
                    Method m = service.getClass().getMethod("endCall", String.class);
                    Object res = m.invoke(service, "com.android.shell");
                    return "{\"ok\":" + Boolean.TRUE.equals(res) + ",\"method\":\"ITelecomService.endCall(pkg)\"}";
                } catch (NoSuchMethodException ignored) {
                    Method m = service.getClass().getMethod("endCall");
                    Object res = m.invoke(service);
                    return "{\"ok\":" + Boolean.TRUE.equals(res) + ",\"method\":\"ITelecomService.endCall()\"}";
                }
            }
        } catch (Throwable ignored) {
        }
        if (context != null) {
            try {
                TelecomManager tm = (TelecomManager) context.getSystemService(Context.TELECOM_SERVICE);
                if (tm != null) {
                    boolean ended = tm.endCall();
                    return "{\"ok\":" + ended + ",\"method\":\"TelecomManager.endCall\"}";
                }
            } catch (Throwable ignored) {
            }
        }
        DeviceInspector.exec(2000, "input", "keyevent", "KEYCODE_ENDCALL");
        return "{\"ok\":true,\"method\":\"input_keyevent_endcall\"}";
    }

    public String setMute(boolean muted) {
        if (audioManager == null) {
            return "{\"ok\":false,\"error\":\"AudioManager unavailable\"}";
        }
        audioManager.setMicrophoneMute(muted);
        boolean actual = audioManager.isMicrophoneMute();
        currentMuted = actual;
        return "{\"ok\":true,\"muted\":" + actual + "}";
    }

    private static Object getITelecomService() throws Exception {
        Class<?> sm = Class.forName("android.os.ServiceManager");
        Method getService = sm.getMethod("getService", String.class);
        IBinder binder = (IBinder) getService.invoke(null, Context.TELECOM_SERVICE);
        if (binder == null) {
            return null;
        }
        Class<?> stub = Class.forName("com.android.internal.telecom.ITelecomService$Stub");
        Method asInterface = stub.getMethod("asInterface", IBinder.class);
        return asInterface.invoke(null, binder);
    }

    public String getCurrentStateJson() {
        return "{"
                + "\"state\":" + JsonUtil.quote(currentState) + ','
                + "\"number\":" + JsonUtil.quote(currentNumber) + ','
                + "\"contact_name\":" + JsonUtil.quote(currentContactName) + ','
                + "\"direction\":" + JsonUtil.quote(currentDirection) + ','
                + "\"call_id\":" + JsonUtil.quote(currentCallId) + ','
                + "\"muted\":" + currentMuted + ','
                + "\"timestamp_ms\":" + lastChangedMs
                + "}";
    }

    public String buildEventJson(String eventName) {
        return "{"
                + "\"event\":" + JsonUtil.quote(eventName) + ','
                + "\"state\":" + JsonUtil.quote(currentState) + ','
                + "\"number\":" + JsonUtil.quote(currentNumber) + ','
                + "\"contact_name\":" + JsonUtil.quote(currentContactName) + ','
                + "\"direction\":" + JsonUtil.quote(currentDirection) + ','
                + "\"call_id\":" + JsonUtil.quote(currentCallId) + ','
                + "\"muted\":" + currentMuted + ','
                + "\"timestamp_ms\":" + lastChangedMs
                + "}";
    }
}
