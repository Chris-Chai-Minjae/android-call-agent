package com.flip4.bridge;

import android.app.PendingIntent;
import android.content.ContentResolver;
import android.content.ContentUris;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;
import android.os.IBinder;
import android.os.ParcelFileDescriptor;
import android.os.Process;
import android.telephony.SmsManager;
import android.telephony.SubscriptionManager;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class SmsController {

    public interface SmsListener {
        void onSmsReceived(String eventJson);
    }

    private static final String SMS_INBOX_URI = "content://sms/inbox";
    private static final String RCS_CHAT_URI = "content://im/chat";
    private static final String MMS_INBOX_URI = "content://mms/inbox";
    private static final String MMS_PART_URI = "content://mms/part";
    private static final String MMS_DRM_URI = "content://mms/drm";
    private static final long POLL_INTERVAL_MS = 3000L;
    private static final long MMS_STAGE_CLEANUP_DELAY_MS = 90_000L;
    static final long RCS_ID_OFFSET = 1_000_000_000L;
    static final long MMS_ID_OFFSET = 2_000_000_000L;
    static final String TRANSPORT_SMS = "sms";
    static final String TRANSPORT_RCS = "rcs";
    static final String TRANSPORT_MMS = "mms";
    static final String TRANSPORT_LMS = "lms";
    static final String ROUTE_EMPTY = "empty";
    static final String ROUTE_TOO_LONG = "too_long";
    static final int MAX_MMS_EMPTY_BODY_RETRIES = 2;
    static final int MAX_SINGLE_PART_CHARS = 68;
    static final int MAX_SINGLE_PART_KOREAN_BYTES = 80;
    static final int MAX_LMS_KOREAN_BYTES = 2000;
    private static final Charset KOREAN_SMS_CHARSET = resolveKoreanCharset();
    private static final Pattern ROW_START_PATTERN = Pattern.compile("(?m)^Row:\\s*\\d+\\s+");
    private static final Pattern ID_FIELD_PATTERN = Pattern.compile("_id=(-?\\d+)");
    private static final Object MMS_STAGE_LOCK = new Object();
    private static long lastStageTimestampMs = 0L;

    interface MessageDivider {
        ArrayList<String> divide(String text);
    }

    private static final class SmsManagerDivider implements MessageDivider {
        private final SmsManager smsManager;

        SmsManagerDivider(SmsManager smsManager) {
            this.smsManager = smsManager;
        }

        @Override
        public ArrayList<String> divide(String text) {
            return divideMessageSafe(smsManager, text);
        }
    }

    private static final class SmsPollerThreadFactory implements ThreadFactory {
        @Override
        public Thread newThread(Runnable r) {
            Thread t = new Thread(r, "flip4-sms-poller");
            t.setDaemon(true);
            return t;
        }
    }

    private static final class SmsPollTask implements Runnable {
        private final SmsController controller;

        SmsPollTask(SmsController controller) {
            this.controller = controller;
        }

        @Override
        public void run() {
            controller.pollOnce();
        }
    }

    static final class SmsItem {
        final long id;
        final String address;
        final String body;
        final long dateMs;
        final String contactName;
        final String transport;

        SmsItem(long id, String address, String body, long dateMs, String contactName) {
            this(id, address, body, dateMs, contactName, TRANSPORT_SMS);
        }

        SmsItem(long id, String address, String body, long dateMs, String contactName, String transport) {
            this.id = id;
            this.address = address;
            this.body = body;
            this.dateMs = dateMs;
            this.contactName = contactName;
            this.transport = (transport != null && !transport.isEmpty()) ? transport : TRANSPORT_SMS;
        }
    }

    private static final class InboxQueryResult {
        final boolean ok;
        final List<SmsItem> items;

        InboxQueryResult(boolean ok, List<SmsItem> items) {
            this.ok = ok;
            this.items = items;
        }
    }

    private static final class MaxIdQueryResult {
        final boolean ok;
        final boolean providerUnavailable;
        final long maxId;

        MaxIdQueryResult(boolean ok, boolean providerUnavailable, long maxId) {
            this.ok = ok;
            this.providerUnavailable = providerUnavailable;
            this.maxId = maxId;
        }
    }

    static final class RcsItem {
        final long rawId;
        final String address;
        final String body;
        final long dateMs;
        final String contentType;

        RcsItem(long rawId, String address, String body, long dateMs, String contentType) {
            this.rawId = rawId;
            this.address = address;
            this.body = body;
            this.dateMs = dateMs;
            this.contentType = contentType;
        }
    }

    private static final class RcsQueryResult {
        final boolean ok;
        final boolean providerUnavailable;
        final List<RcsItem> items;

        RcsQueryResult(boolean ok, boolean providerUnavailable, List<RcsItem> items) {
            this.ok = ok;
            this.providerUnavailable = providerUnavailable;
            this.items = items;
        }
    }

    static final class MmsHeader {
        final long rawId;
        final long rawDate;

        MmsHeader(long rawId, long rawDate) {
            this.rawId = rawId;
            this.rawDate = rawDate;
        }
    }

    private static final class MmsHeaderQueryResult {
        final boolean ok;
        final List<MmsHeader> items;

        MmsHeaderQueryResult(boolean ok, List<MmsHeader> items) {
            this.ok = ok;
            this.items = items;
        }
    }

    static final class MmsPartItem {
        final long partId;
        final String text;

        MmsPartItem(long partId, String text) {
            this.partId = partId;
            this.text = text;
        }
    }

    private static final class MatchedISmsMethod {
        final Method method;
        final int variant;

        MatchedISmsMethod(Method method, int variant) {
            this.method = method;
            this.variant = variant;
        }
    }

    private static final class MatchedIMmsMethod {
        final Method method;
        final int argCount;

        MatchedIMmsMethod(Method method, int argCount) {
            this.method = method;
            this.argCount = argCount;
        }
    }

    private static final class StagedMmsPdu {
        final Uri uri;
        final long id;

        StagedMmsPdu(Uri uri, long id) {
            this.uri = uri;
            this.id = id;
        }
    }

    private static final class MmsCleanupTask implements Runnable {
        private final Context context;
        private final long drmId;

        MmsCleanupTask(Context context, long drmId) {
            this.context = context;
            this.drmId = drmId;
        }

        @Override
        public void run() {
            deleteStagedMmsPduQuietly(context, drmId);
        }
    }

    private static final class ExternalMmsProvider implements AutoCloseable {
        private final Object activityManager;
        private final IBinder token;
        private final Object provider;
        private final Object attributionSource;
        private final Method insertMethod;
        private final Method openFileMethod;
        private final Method deleteMethod;

        private ExternalMmsProvider(
                Object activityManager,
                IBinder token,
                Object provider,
                Object attributionSource,
                Method insertMethod,
                Method openFileMethod,
                Method deleteMethod) {
            this.activityManager = activityManager;
            this.token = token;
            this.provider = provider;
            this.attributionSource = attributionSource;
            this.insertMethod = insertMethod;
            this.openFileMethod = openFileMethod;
            this.deleteMethod = deleteMethod;
        }

        static ExternalMmsProvider acquire() throws Exception {
            Class<?> amClass = Class.forName("android.app.ActivityManager");
            Object am = amClass.getMethod("getService").invoke(null);
            if (am == null) {
                throw new IllegalStateException("ActivityManager.getService() returned null");
            }
            IBinder token = new Binder();
            Method getExternal = am.getClass().getMethod(
                    "getContentProviderExternal",
                    String.class,
                    int.class,
                    IBinder.class,
                    String.class);
            Object holder = getExternal.invoke(am, "mms", Integer.valueOf(0), token, "*cmd*");
            if (holder == null) {
                throw new IllegalStateException("getContentProviderExternal(\"mms\") returned null");
            }
            Object provider = holder.getClass().getField("provider").get(holder);
            if (provider == null) {
                closeQuietly(am, token);
                throw new IllegalStateException("ContentProviderHolder.provider is null");
            }

            try {
                int uid = Process.myUid();
                String pkg = uid == 0 ? "root" : (uid == 2000 ? "com.android.shell" : "android");
                Class<?> attrClass = Class.forName("android.content.AttributionSource");
                Object attr = attrClass
                        .getConstructor(int.class, String.class, String.class)
                        .newInstance(Integer.valueOf(uid), pkg, null);
                Class<?> cancelClass = Class.forName("android.os.ICancellationSignal");
                Class<?> lookup = resolveBinderLookupClass(provider, "android.content.IContentProvider");
                Method insertM = lookup.getMethod(
                        "insert",
                        attrClass,
                        Uri.class,
                        ContentValues.class,
                        Bundle.class);
                Method openFileM = lookup.getMethod(
                        "openFile",
                        attrClass,
                        Uri.class,
                        String.class,
                        cancelClass);
                Method deleteM = lookup.getMethod(
                        "delete",
                        attrClass,
                        Uri.class,
                        Bundle.class);
                return new ExternalMmsProvider(am, token, provider, attr, insertM, openFileM, deleteM);
            } catch (Throwable t) {
                closeQuietly(am, token);
                Throwable cause = unwrapInvocationError(t);
                if (cause instanceof Exception) {
                    throw (Exception) cause;
                }
                throw new RuntimeException(cause);
            }
        }

        Uri insert(Uri uri, ContentValues values) throws Exception {
            try {
                return (Uri) insertMethod.invoke(provider, attributionSource, uri, values, Bundle.EMPTY);
            } catch (InvocationTargetException ite) {
                Throwable cause = unwrapInvocationError(ite);
                if (cause instanceof Exception) {
                    throw (Exception) cause;
                }
                throw new RuntimeException(cause);
            }
        }

        ParcelFileDescriptor openFile(Uri uri, String mode) throws Exception {
            try {
                return (ParcelFileDescriptor) openFileMethod.invoke(provider, attributionSource, uri, mode, null);
            } catch (InvocationTargetException ite) {
                Throwable cause = unwrapInvocationError(ite);
                if (cause instanceof Exception) {
                    throw (Exception) cause;
                }
                throw new RuntimeException(cause);
            }
        }

        int delete(Uri uri, String selection, String[] selectionArgs) throws Exception {
            Bundle extras = new Bundle();
            extras.putString(ContentResolver.QUERY_ARG_SQL_SELECTION, selection);
            extras.putStringArray(ContentResolver.QUERY_ARG_SQL_SELECTION_ARGS, selectionArgs);
            try {
                Integer count = (Integer) deleteMethod.invoke(provider, attributionSource, uri, extras);
                return count != null ? count.intValue() : 0;
            } catch (InvocationTargetException ite) {
                Throwable cause = unwrapInvocationError(ite);
                if (cause instanceof Exception) {
                    throw (Exception) cause;
                }
                throw new RuntimeException(cause);
            }
        }

        @Override
        public void close() {
            closeQuietly(activityManager, token);
        }

        private static void closeQuietly(Object am, IBinder tok) {
            if (am == null || tok == null) {
                return;
            }
            try {
                Method remove = am.getClass().getMethod(
                        "removeContentProviderExternalAsUser",
                        String.class,
                        IBinder.class,
                        int.class);
                remove.invoke(am, "mms", tok, Integer.valueOf(0));
            } catch (Throwable ignored) {
            }
        }
    }

    private final Context context;
    private final TelecomController telecom;
    private final List<SmsListener> listeners = new CopyOnWriteArrayList<>();
    private final ScheduledExecutorService poller =
            Executors.newSingleThreadScheduledExecutor(new SmsPollerThreadFactory());
    private final AtomicBoolean started = new AtomicBoolean(false);

    private volatile long lastSeenId = -1L;
    private volatile boolean smsSeeded = false;
    private volatile long lastSeenRcsId = -1L;
    private volatile boolean rcsSeeded = false;
    private volatile boolean rcsAvailable = true;
    private volatile long lastSeenMmsId = -1L;
    private volatile boolean mmsSeeded = false;
    private final Map<Long, Integer> pendingMmsRetries = new HashMap<>();

    public SmsController(Context context, TelecomController telecom) {
        this.context = context;
        this.telecom = telecom;
        ensureTelephonyServiceManagerInitialized();
    }

    public void start() {
        if (!started.compareAndSet(false, true)) {
            return;
        }
        ensureTelephonyServiceManagerInitialized();
        seedAllProviders();
        poller.scheduleWithFixedDelay(new SmsPollTask(this), POLL_INTERVAL_MS, POLL_INTERVAL_MS, TimeUnit.MILLISECONDS);
    }

    public void stop() {
        poller.shutdownNow();
    }

    public void addListener(SmsListener listener) {
        if (listener != null) {
            listeners.add(listener);
        }
    }

    public void removeListener(SmsListener listener) {
        if (listener != null) {
            listeners.remove(listener);
        }
    }

    public String sendSms(String rawPhoneNumber, String text) {
        String dest = sanitizePhoneNumber(rawPhoneNumber);
        if (dest.isEmpty()) {
            return buildSendErrorJson("", 0, null, "phone_number is required");
        }
        String normalized = normalizeOutboundText(text);
        if (normalized.isEmpty()) {
            return buildSendErrorJson(dest, 0, null, "text is required");
        }

        try {
            ensureTelephonyServiceManagerInitialized();
            boolean tsmReady = isTelephonyServiceManagerReady();
            int subId = resolveDefaultSmsSubId();
            SmsManager smsManager = resolveSmsManager(subId);
            String route = classifyOutboundTransport(new SmsManagerDivider(smsManager), normalized);

            if (ROUTE_EMPTY.equals(route)) {
                return buildSendErrorJson(dest, 0, null, "text is required");
            }
            if (ROUTE_TOO_LONG.equals(route)) {
                return buildSendErrorJson(
                        dest,
                        0,
                        TRANSPORT_LMS,
                        "text exceeds LMS limit (" + MAX_LMS_KOREAN_BYTES + " Korean bytes)");
            }
            if (TRANSPORT_LMS.equals(route)) {
                return sendLmsSingleMessage(dest, normalized, tsmReady, subId, smsManager);
            }

            Throwable smsManagerFailure = null;
            if (tsmReady && smsManager != null) {
                try {
                    smsManager.sendTextMessage(dest, null, normalized, null, null);
                    return buildSendSuccessJson(
                            1,
                            TRANSPORT_SMS,
                            dest,
                            "single_part:SmsManager.sendTextMessage");
                } catch (Throwable t) {
                    smsManagerFailure = unwrapInvocationError(t);
                }
            }

            Object isms = getISmsService();
            if (isms != null && subId >= 0) {
                String methodUsed = sendSingleSmsViaISms(isms, subId, resolveCallingPackage(), dest, normalized);
                return buildSendSuccessJson(1, TRANSPORT_SMS, dest, "single_part:ISms." + methodUsed);
            }

            if (smsManagerFailure != null) {
                throw smsManagerFailure;
            }
            String errDetail = isms == null
                    ? "ISms binder unavailable"
                    : (subId < 0 ? "defaultSmsSubId unavailable" : "SmsManager unavailable");
            return buildSendErrorJson(dest, 0, TRANSPORT_SMS, errDetail);
        } catch (Throwable t) {
            return buildSendErrorJson(dest, 0, null, extractErrorMessage(t));
        }
    }

    public String getStatusJson() {
        ensureTelephonyServiceManagerInitialized();
        boolean tsmReady = isTelephonyServiceManagerReady();
        Object isms = getISmsService();
        boolean ismsReady = isms != null;
        Object imms = getIMmsService();
        boolean immsReady = imms != null;
        MatchedIMmsMethod immsMethod = findIMmsSendMethod(imms);
        int subId = resolveDefaultSmsSubId();
        SmsManager smsManager = resolveSmsManager(subId);
        boolean smsMgrReady = tsmReady && smsManager != null;
        boolean lmsReady = subId >= 0 && ((immsReady && immsMethod != null) || (smsMgrReady && context != null));
        String callingPkg = resolveCallingPackage();
        List<String> sendMethods = new ArrayList<>();
        if (smsMgrReady) {
            sendMethods.add("single_part:SmsManager.sendTextMessage");
        }
        if (isms != null) {
            MatchedISmsMethod single = findSingleSendMethod(isms);
            if (single != null) {
                sendMethods.add("single_part:ISms." + single.method.getName());
            }
        }
        if (immsMethod != null) {
            sendMethods.add("lms:IMms." + immsMethod.method.getName());
        }
        if (smsMgrReady && context != null) {
            sendMethods.add("lms:SmsManager.sendMultimediaMessage");
        }
        return "{"
                + "\"ok\":true,"
                + "\"telephony_service_manager_ready\":" + tsmReady + ','
                + "\"isms_binder_ready\":" + ismsReady + ','
                + "\"imms_binder_ready\":" + immsReady + ','
                + "\"lms_ready\":" + lmsReady + ','
                + "\"sms_max_korean_bytes\":" + MAX_SINGLE_PART_KOREAN_BYTES + ','
                + "\"lms_max_korean_bytes\":" + MAX_LMS_KOREAN_BYTES + ','
                + "\"default_sms_sub_id\":" + subId + ','
                + "\"last_seen_id\":" + lastSeenId + ','
                + "\"last_seen_rcs_id\":" + lastSeenRcsId + ','
                + "\"rcs_available\":" + rcsAvailable + ','
                + "\"last_seen_mms_id\":" + lastSeenMmsId + ','
                + "\"calling_package\":" + JsonUtil.quote(callingPkg) + ','
                + "\"send_methods\":" + JsonUtil.stringArray(sendMethods)
                + "}";
    }

    public String getInboxJson(long sinceId, int limit) {
        long safeSince = Math.max(0L, sinceId);
        int safeLimit = Math.max(1, Math.min(limit, 100));

        InboxQueryResult result = queryInbox(safeSince, safeLimit);
        if (!result.ok) {
            return "{"
                    + "\"ok\":false,"
                    + "\"since_id\":" + safeSince + ','
                    + "\"limit\":" + safeLimit + ','
                    + "\"last_seen_id\":" + lastSeenId + ','
                    + "\"messages\":[],"
                    + "\"error\":\"failed to query sms inbox\""
                    + "}";
        }

        StringBuilder sb = new StringBuilder();
        sb.append('{');
        sb.append("\"ok\":true,");
        sb.append("\"since_id\":").append(safeSince).append(',');
        sb.append("\"limit\":").append(safeLimit).append(',');
        sb.append("\"last_seen_id\":").append(lastSeenId).append(',');
        sb.append("\"messages\":[");
        for (int i = 0; i < result.items.size(); i++) {
            if (i > 0) {
                sb.append(',');
            }
            SmsItem item = result.items.get(i);
            sb.append('{');
            sb.append("\"id\":").append(item.id).append(',');
            sb.append("\"address\":").append(JsonUtil.quote(item.address)).append(',');
            sb.append("\"body\":").append(JsonUtil.quote(item.body)).append(',');
            sb.append("\"date_ms\":").append(item.dateMs).append(',');
            sb.append("\"contact_name\":").append(JsonUtil.quote(item.contactName));
            sb.append('}');
        }
        sb.append("]}");
        return sb.toString();
    }

    public void pollOnce() {
        pollSmsOnce();
        pollRcsOnce();
        pollMmsOnce();
    }

    private void pollSmsOnce() {
        try {
            if (!smsSeeded || lastSeenId < 0L) {
                seedLastSeenSmsId();
                return;
            }
            long currentLast = lastSeenId;
            InboxQueryResult result = queryInbox(currentLast, 50);
            if (!result.ok || result.items.isEmpty()) {
                return;
            }
            for (int i = 0; i < result.items.size(); i++) {
                SmsItem item = result.items.get(i);
                if (item.id <= lastSeenId) {
                    continue;
                }
                lastSeenId = item.id;
                dispatchSmsItem(item);
            }
        } catch (Throwable ignored) {
        }
    }

    private void pollRcsOnce() {
        if (!rcsAvailable) {
            return;
        }
        try {
            if (!rcsSeeded || lastSeenRcsId < 0L) {
                seedLastSeenRcsId();
                return;
            }
            long currentLast = lastSeenRcsId;
            RcsQueryResult result = queryRcsChat(currentLast, 50);
            if (!result.ok) {
                if (result.providerUnavailable) {
                    rcsAvailable = false;
                }
                return;
            }
            if (result.items.isEmpty()) {
                return;
            }
            for (int i = 0; i < result.items.size(); i++) {
                RcsItem item = result.items.get(i);
                if (item.rawId <= lastSeenRcsId) {
                    continue;
                }
                lastSeenRcsId = item.rawId;
                if (!isEligibleRcsText(item.contentType, item.body)) {
                    continue;
                }
                String address = normalizeIncomingAddress(item.address);
                String contactName = resolveContactNameSafe(address);
                long dateMs = normalizeTimestampMs(item.dateMs);
                SmsItem smsItem = new SmsItem(
                        RCS_ID_OFFSET + item.rawId,
                        address,
                        item.body.trim(),
                        dateMs,
                        contactName,
                        TRANSPORT_RCS);
                dispatchSmsItem(smsItem);
            }
        } catch (Throwable ignored) {
        }
    }

    private void pollMmsOnce() {
        try {
            if (!mmsSeeded || lastSeenMmsId < 0L) {
                seedLastSeenMmsId();
                return;
            }
            long currentLast = lastSeenMmsId;
            MmsHeaderQueryResult result = queryMmsHeaders(currentLast, 50);
            if (!result.ok || result.items.isEmpty()) {
                return;
            }
            for (int i = 0; i < result.items.size(); i++) {
                MmsHeader header = result.items.get(i);
                if (header.rawId <= lastSeenMmsId) {
                    continue;
                }
                String address = queryMmsSenderAddress(header.rawId);
                String body = queryMmsTextBody(header.rawId);
                if (body.trim().isEmpty() || address.isEmpty()) {
                    if (shouldSkipAndAdvanceEmptyMms(pendingMmsRetries, header.rawId)) {
                        lastSeenMmsId = header.rawId;
                        prunePendingMmsRetries(pendingMmsRetries, lastSeenMmsId);
                        continue;
                    }
                    break;
                }
                pendingMmsRetries.remove(Long.valueOf(header.rawId));
                lastSeenMmsId = header.rawId;
                prunePendingMmsRetries(pendingMmsRetries, lastSeenMmsId);

                String contactName = resolveContactNameSafe(address);
                long dateMs = normalizeTimestampMs(header.rawDate);
                SmsItem smsItem = new SmsItem(
                        MMS_ID_OFFSET + header.rawId,
                        address,
                        body.trim(),
                        dateMs,
                        contactName,
                        TRANSPORT_MMS);
                dispatchSmsItem(smsItem);
            }
        } catch (Throwable ignored) {
        }
    }

    private void dispatchSmsItem(SmsItem item) {
        String eventJson = buildSmsReceivedEventJson(item);
        for (int j = 0; j < listeners.size(); j++) {
            SmsListener listener = listeners.get(j);
            try {
                listener.onSmsReceived(eventJson);
            } catch (Throwable ignored) {
            }
        }
    }

    private void seedAllProviders() {
        seedLastSeenSmsId();
        seedLastSeenRcsId();
        seedLastSeenMmsId();
    }

    private void seedLastSeenSmsId() {
        MaxIdQueryResult res = queryMaxProviderId(SMS_INBOX_URI, "type = 1", "type=1");
        if (res.ok && res.maxId >= 0L) {
            lastSeenId = res.maxId;
            smsSeeded = true;
        }
    }

    private void seedLastSeenRcsId() {
        if (!rcsAvailable) {
            return;
        }
        MaxIdQueryResult res = queryMaxProviderId(RCS_CHAT_URI, "type = 1", "type=1");
        if (res.ok && res.maxId >= 0L) {
            lastSeenRcsId = res.maxId;
            rcsSeeded = true;
            rcsAvailable = true;
        } else if (res.providerUnavailable) {
            rcsAvailable = false;
        }
    }

    private void seedLastSeenMmsId() {
        MaxIdQueryResult res = queryMaxProviderId(MMS_INBOX_URI, "msg_box = 1", "msg_box=1");
        if (res.ok && res.maxId >= 0L) {
            lastSeenMmsId = res.maxId;
            mmsSeeded = true;
        }
    }

    private MaxIdQueryResult queryMaxProviderId(String uriStr, String crSelection, String shellWhere) {
        boolean sawUnavailable = false;
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(uriStr);
                    try (Cursor cursor = cr.query(uri, new String[] { "_id" }, crSelection, null, "_id DESC")) {
                        if (cursor != null) {
                            if (cursor.moveToFirst()) {
                                return new MaxIdQueryResult(true, false, cursor.getLong(0));
                            }
                            return new MaxIdQueryResult(true, false, 0L);
                        }
                    }
                }
            } catch (Throwable t) {
                if (isProviderUnavailableThrowable(t)) {
                    sawUnavailable = true;
                }
            }
        }

        MaxIdQueryResult direct = queryMaxIdViaShell(uriStr, shellWhere, false);
        if (direct.ok) {
            return direct;
        }
        if (direct.providerUnavailable) {
            sawUnavailable = true;
        }

        MaxIdQueryResult rooted = queryMaxIdViaShell(uriStr, shellWhere, true);
        if (rooted.ok) {
            return rooted;
        }
        if (rooted.providerUnavailable) {
            sawUnavailable = true;
        }
        return new MaxIdQueryResult(false, sawUnavailable, -1L);
    }

    private MaxIdQueryResult queryMaxIdViaShell(String uriStr, String shellWhere, boolean useSu) {
        try {
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri " + uriStr + " --projection _id --where \""
                                + shellWhere + "\" --sort \"_id DESC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        uriStr,
                        "--projection",
                        "_id",
                        "--where",
                        shellWhere,
                        "--sort",
                        "_id DESC");
            }
            if (out == null) {
                return new MaxIdQueryResult(false, false, -1L);
            }
            String trimmed = out.trim();
            if (trimmed.contains("No result found.")) {
                return new MaxIdQueryResult(true, false, 0L);
            }
            if (isProviderUnavailableOutput(trimmed)) {
                return new MaxIdQueryResult(false, true, -1L);
            }
            if (trimmed.startsWith("ERROR:")) {
                return new MaxIdQueryResult(false, false, -1L);
            }
            Matcher m = ID_FIELD_PATTERN.matcher(trimmed);
            long maxId = -1L;
            while (m.find()) {
                try {
                    long candidate = Long.parseLong(m.group(1));
                    if (candidate > maxId) {
                        maxId = candidate;
                    }
                } catch (NumberFormatException ignored) {
                }
            }
            if (maxId >= 0L) {
                return new MaxIdQueryResult(true, false, maxId);
            }
            return new MaxIdQueryResult(false, false, -1L);
        } catch (Throwable t) {
            return new MaxIdQueryResult(false, isProviderUnavailableThrowable(t), -1L);
        }
    }

    private InboxQueryResult queryInbox(long sinceId, int limit) {
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(SMS_INBOX_URI);
                    String[] projection = new String[] { "_id", "address", "body", "date" };
                    String selection = "type = 1 AND _id > ?";
                    String[] selectionArgs = new String[] { String.valueOf(sinceId) };
                    try (Cursor cursor = cr.query(uri, projection, selection, selectionArgs, "_id ASC")) {
                        if (cursor != null) {
                            List<SmsItem> items = new ArrayList<>();
                            while (cursor.moveToNext() && items.size() < limit) {
                                long id = cursor.getLong(0);
                                String address = safeNonNull(cursor.getString(1));
                                String body = safeNonNull(cursor.getString(2));
                                long dateMs = cursor.getLong(3);
                                String contactName = resolveContactNameSafe(address);
                                items.add(new SmsItem(id, address, body, dateMs, contactName));
                            }
                            sortItemsByIdAsc(items);
                            return new InboxQueryResult(true, items);
                        }
                    }
                }
            } catch (Throwable ignored) {
            }
        }

        InboxQueryResult direct = queryInboxViaShell(sinceId, limit, false);
        if (direct.ok) {
            return direct;
        }
        return queryInboxViaShell(sinceId, limit, true);
    }

    private InboxQueryResult queryInboxViaShell(long sinceId, int limit, boolean useSu) {
        try {
            String whereClause = "type=1 AND _id>" + sinceId;
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri content://sms/inbox --projection _id:address:date:type:body --where \""
                                + whereClause + "\" --sort \"_id ASC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        SMS_INBOX_URI,
                        "--projection",
                        "_id:address:date:type:body",
                        "--where",
                        whereClause,
                        "--sort",
                        "_id ASC");
            }
            if (out == null) {
                return new InboxQueryResult(false, new ArrayList<SmsItem>());
            }
            String trimmed = out.trim();
            if (trimmed.contains("No result found.")) {
                return new InboxQueryResult(true, new ArrayList<SmsItem>());
            }
            if (trimmed.startsWith("ERROR:") || trimmed.contains("Error while accessing provider")
                    || trimmed.contains("Permission Denial") || trimmed.contains("SecurityException")) {
                return new InboxQueryResult(false, new ArrayList<SmsItem>());
            }

            List<SmsItem> parsed = parseContentQueryRows(out);
            sortItemsByIdAsc(parsed);
            if (parsed.size() > limit) {
                parsed = new ArrayList<>(parsed.subList(0, limit));
            }
            return new InboxQueryResult(true, parsed);
        } catch (Throwable ignored) {
            return new InboxQueryResult(false, new ArrayList<SmsItem>());
        }
    }

    private RcsQueryResult queryRcsChat(long sinceId, int limit) {
        boolean sawUnavailable = false;
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(RCS_CHAT_URI);
                    String[] projection = new String[] { "_id", "address", "body", "date", "content_type" };
                    String selection = "type = 1 AND _id > ?";
                    String[] selectionArgs = new String[] { String.valueOf(sinceId) };
                    try (Cursor cursor = cr.query(uri, projection, selection, selectionArgs, "_id ASC")) {
                        if (cursor != null) {
                            List<RcsItem> items = new ArrayList<>();
                            while (cursor.moveToNext() && items.size() < limit) {
                                long id = cursor.getLong(0);
                                String address = safeNonNull(cursor.getString(1));
                                String body = safeNonNull(cursor.getString(2));
                                long dateMs = cursor.getLong(3);
                                String contentType = safeNonNull(cursor.getString(4));
                                items.add(new RcsItem(id, address, body, dateMs, contentType));
                            }
                            sortRcsItemsByIdAsc(items);
                            return new RcsQueryResult(true, false, items);
                        }
                    }
                }
            } catch (Throwable t) {
                if (isProviderUnavailableThrowable(t)) {
                    sawUnavailable = true;
                }
            }
        }

        RcsQueryResult direct = queryRcsViaShell(sinceId, limit, false);
        if (direct.ok) {
            return direct;
        }
        if (direct.providerUnavailable) {
            sawUnavailable = true;
        }
        RcsQueryResult rooted = queryRcsViaShell(sinceId, limit, true);
        if (rooted.ok) {
            return rooted;
        }
        if (rooted.providerUnavailable) {
            sawUnavailable = true;
        }
        return new RcsQueryResult(false, sawUnavailable, new ArrayList<RcsItem>());
    }

    private RcsQueryResult queryRcsViaShell(long sinceId, int limit, boolean useSu) {
        try {
            String whereClause = "type=1 AND _id>" + sinceId;
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri content://im/chat --projection _id:address:date:type:content_type:body --where \""
                                + whereClause + "\" --sort \"_id ASC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        RCS_CHAT_URI,
                        "--projection",
                        "_id:address:date:type:content_type:body",
                        "--where",
                        whereClause,
                        "--sort",
                        "_id ASC");
            }
            if (out == null) {
                return new RcsQueryResult(false, false, new ArrayList<RcsItem>());
            }
            String trimmed = out.trim();
            if (trimmed.contains("No result found.")) {
                return new RcsQueryResult(true, false, new ArrayList<RcsItem>());
            }
            if (isProviderUnavailableOutput(trimmed)) {
                return new RcsQueryResult(false, true, new ArrayList<RcsItem>());
            }
            if (trimmed.startsWith("ERROR:")) {
                return new RcsQueryResult(false, false, new ArrayList<RcsItem>());
            }
            List<RcsItem> parsed = parseRcsContentQueryRows(out);
            sortRcsItemsByIdAsc(parsed);
            if (parsed.size() > limit) {
                parsed = new ArrayList<>(parsed.subList(0, limit));
            }
            return new RcsQueryResult(true, false, parsed);
        } catch (Throwable t) {
            return new RcsQueryResult(false, isProviderUnavailableThrowable(t), new ArrayList<RcsItem>());
        }
    }

    private MmsHeaderQueryResult queryMmsHeaders(long sinceId, int limit) {
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(MMS_INBOX_URI);
                    String[] projection = new String[] { "_id", "date" };
                    String selection = "msg_box = 1 AND _id > ?";
                    String[] selectionArgs = new String[] { String.valueOf(sinceId) };
                    try (Cursor cursor = cr.query(uri, projection, selection, selectionArgs, "_id ASC")) {
                        if (cursor != null) {
                            List<MmsHeader> items = new ArrayList<>();
                            while (cursor.moveToNext() && items.size() < limit) {
                                long id = cursor.getLong(0);
                                long date = cursor.getLong(1);
                                items.add(new MmsHeader(id, date));
                            }
                            sortMmsHeadersByIdAsc(items);
                            return new MmsHeaderQueryResult(true, items);
                        }
                    }
                }
            } catch (Throwable ignored) {
            }
        }

        MmsHeaderQueryResult direct = queryMmsHeadersViaShell(sinceId, limit, false);
        if (direct.ok) {
            return direct;
        }
        return queryMmsHeadersViaShell(sinceId, limit, true);
    }

    private MmsHeaderQueryResult queryMmsHeadersViaShell(long sinceId, int limit, boolean useSu) {
        try {
            String whereClause = "msg_box=1 AND _id>" + sinceId;
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri content://mms/inbox --projection _id:date:msg_box --where \""
                                + whereClause + "\" --sort \"_id ASC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        MMS_INBOX_URI,
                        "--projection",
                        "_id:date:msg_box",
                        "--where",
                        whereClause,
                        "--sort",
                        "_id ASC");
            }
            if (out == null) {
                return new MmsHeaderQueryResult(false, new ArrayList<MmsHeader>());
            }
            String trimmed = out.trim();
            if (trimmed.contains("No result found.")) {
                return new MmsHeaderQueryResult(true, new ArrayList<MmsHeader>());
            }
            if (trimmed.startsWith("ERROR:") || isProviderUnavailableOutput(trimmed)) {
                return new MmsHeaderQueryResult(false, new ArrayList<MmsHeader>());
            }
            List<MmsHeader> parsed = parseMmsInboxRows(out);
            sortMmsHeadersByIdAsc(parsed);
            if (parsed.size() > limit) {
                parsed = new ArrayList<>(parsed.subList(0, limit));
            }
            return new MmsHeaderQueryResult(true, parsed);
        } catch (Throwable ignored) {
            return new MmsHeaderQueryResult(false, new ArrayList<MmsHeader>());
        }
    }

    private String queryMmsSenderAddress(long rawId) {
        String addrUri = "content://mms/" + rawId + "/addr";
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(addrUri);
                    try (Cursor cursor = cr.query(uri, new String[] { "address" }, "type = 137", null, "_id ASC")) {
                        if (cursor != null) {
                            while (cursor.moveToNext()) {
                                String norm = normalizeIncomingAddress(cursor.getString(0));
                                if (!norm.isEmpty()) {
                                    return norm;
                                }
                            }
                            return "";
                        }
                    }
                }
            } catch (Throwable ignored) {
            }
        }

        String directOut = queryMmsAddrViaShell(addrUri, false);
        if (directOut != null) {
            String parsed = parseMmsAddrRows(directOut);
            if (!parsed.isEmpty()) {
                return parsed;
            }
        }
        String rootOut = queryMmsAddrViaShell(addrUri, true);
        if (rootOut != null) {
            return parseMmsAddrRows(rootOut);
        }
        return "";
    }

    private static String queryMmsAddrViaShell(String addrUri, boolean useSu) {
        try {
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri " + addrUri
                                + " --projection _id:address:type --where \"type=137\" --sort \"_id ASC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        addrUri,
                        "--projection",
                        "_id:address:type",
                        "--where",
                        "type=137",
                        "--sort",
                        "_id ASC");
            }
            if (out == null) {
                return null;
            }
            String trimmed = out.trim();
            if (trimmed.startsWith("ERROR:") || isProviderUnavailableOutput(trimmed)) {
                return null;
            }
            return out;
        } catch (Throwable ignored) {
            return null;
        }
    }

    private String queryMmsTextBody(long rawId) {
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                if (cr != null) {
                    Uri uri = Uri.parse(MMS_PART_URI);
                    String[] projection = new String[] { "_id", "text" };
                    String selection = "mid = ? AND ct = 'text/plain'";
                    String[] selectionArgs = new String[] { String.valueOf(rawId) };
                    try (Cursor cursor = cr.query(uri, projection, selection, selectionArgs, "_id ASC")) {
                        if (cursor != null) {
                            List<MmsPartItem> parts = new ArrayList<>();
                            while (cursor.moveToNext()) {
                                long partId = cursor.getLong(0);
                                String text = safeNonNull(cursor.getString(1));
                                if (!text.trim().isEmpty()) {
                                    parts.add(new MmsPartItem(partId, text));
                                }
                            }
                            return joinMmsPartItems(parts);
                        }
                    }
                }
            } catch (Throwable ignored) {
            }
        }

        String directOut = queryMmsPartsViaShell(rawId, false);
        if (directOut != null) {
            String body = parseMmsPartRows(directOut);
            if (!body.isEmpty() || directOut.trim().contains("No result found.")) {
                return body;
            }
        }
        String rootOut = queryMmsPartsViaShell(rawId, true);
        if (rootOut != null) {
            return parseMmsPartRows(rootOut);
        }
        return "";
    }

    private static String queryMmsPartsViaShell(long rawId, boolean useSu) {
        try {
            String whereClause = "mid=" + rawId + " AND ct='text/plain'";
            String out;
            if (useSu) {
                out = DeviceInspector.exec(
                        3000,
                        "su",
                        "-c",
                        "content query --uri content://mms/part --projection _id:mid:ct:text --where \""
                                + whereClause + "\" --sort \"_id ASC\"");
            } else {
                out = DeviceInspector.exec(
                        3000,
                        "content",
                        "query",
                        "--uri",
                        MMS_PART_URI,
                        "--projection",
                        "_id:mid:ct:text",
                        "--where",
                        whereClause,
                        "--sort",
                        "_id ASC");
            }
            if (out == null) {
                return null;
            }
            String trimmed = out.trim();
            if (trimmed.startsWith("ERROR:") || isProviderUnavailableOutput(trimmed)) {
                return null;
            }
            return out;
        } catch (Throwable ignored) {
            return null;
        }
    }

    static List<RcsItem> parseRcsContentQueryRows(String out) {
        List<RcsItem> items = new ArrayList<>();
        List<String> rows = splitContentQueryRows(out);
        for (int i = 0; i < rows.size(); i++) {
            RcsItem item = parseSingleRcsRow(rows.get(i));
            if (item != null) {
                items.add(item);
            }
        }
        sortRcsItemsByIdAsc(items);
        return items;
    }

    private static RcsItem parseSingleRcsRow(String rowText) {
        if (rowText == null || rowText.isEmpty()) {
            return null;
        }
        int bodyMarker = rowText.indexOf(", body=");
        String head = bodyMarker >= 0 ? rowText.substring(0, bodyMarker) : rowText;
        String body = bodyMarker >= 0 ? rowText.substring(bodyMarker + 7) : "";
        if ("NULL".equals(body) || "null".equals(body)) {
            body = "";
        }

        long id = parseLongField(head, "_id=", -1L);
        if (id < 0L) {
            return null;
        }
        String address = parseStringField(head, "address=");
        long dateMs = parseLongField(head, "date=", 0L);
        String contentType = parseStringField(head, "content_type=");
        return new RcsItem(id, address, body, dateMs, contentType);
    }

    static List<MmsHeader> parseMmsInboxRows(String out) {
        List<MmsHeader> items = new ArrayList<>();
        List<String> rows = splitContentQueryRows(out);
        for (int i = 0; i < rows.size(); i++) {
            String rowText = rows.get(i);
            long id = parseLongField(rowText, "_id=", -1L);
            if (id < 0L) {
                continue;
            }
            long date = parseLongField(rowText, "date=", 0L);
            items.add(new MmsHeader(id, date));
        }
        sortMmsHeadersByIdAsc(items);
        return items;
    }

    static String parseMmsAddrRows(String out) {
        List<String> rows = splitContentQueryRows(out);
        for (int i = 0; i < rows.size(); i++) {
            String rawAddr = parseStringField(rows.get(i), "address=");
            String norm = normalizeIncomingAddress(rawAddr);
            if (!norm.isEmpty()) {
                return norm;
            }
        }
        return "";
    }

    static String parseMmsPartRows(String out) {
        List<MmsPartItem> parts = new ArrayList<>();
        List<String> rows = splitContentQueryRows(out);
        for (int i = 0; i < rows.size(); i++) {
            String rowText = rows.get(i);
            int textMarker = rowText.indexOf(", text=");
            String head;
            String textVal;
            if (textMarker >= 0) {
                head = rowText.substring(0, textMarker);
                textVal = rowText.substring(textMarker + 7);
            } else if (rowText.startsWith("text=")) {
                head = "";
                textVal = rowText.substring(5);
            } else {
                continue;
            }
            if ("NULL".equals(textVal) || "null".equals(textVal)) {
                textVal = "";
            }
            if (textVal.trim().isEmpty()) {
                continue;
            }
            long partId = parseLongField(head, "_id=", i);
            parts.add(new MmsPartItem(partId, textVal));
        }
        return joinMmsPartItems(parts);
    }

    private static String joinMmsPartItems(List<MmsPartItem> parts) {
        if (parts.isEmpty()) {
            return "";
        }
        sortMmsPartItemsByIdAsc(parts);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < parts.size(); i++) {
            String partText = parts.get(i).text;
            if (partText == null || partText.trim().isEmpty()) {
                continue;
            }
            if (sb.length() > 0) {
                sb.append('\n');
            }
            sb.append(partText);
        }
        return sb.toString();
    }

    private static List<String> splitContentQueryRows(String out) {
        List<String> rows = new ArrayList<>();
        if (out == null || out.isEmpty()) {
            return rows;
        }
        Matcher matcher = ROW_START_PATTERN.matcher(out);
        List<Integer> starts = new ArrayList<>();
        List<Integer> contentStarts = new ArrayList<>();
        while (matcher.find()) {
            starts.add(matcher.start());
            contentStarts.add(matcher.end());
        }
        for (int i = 0; i < starts.size(); i++) {
            int begin = contentStarts.get(i);
            int end = (i + 1 < starts.size()) ? starts.get(i + 1) : out.length();
            String rowText = out.substring(begin, end).trim();
            if (!rowText.isEmpty()) {
                rows.add(rowText);
            }
        }
        return rows;
    }

    private List<SmsItem> parseContentQueryRows(String out) {
        List<SmsItem> items = new ArrayList<>();
        List<String> rows = splitContentQueryRows(out);
        for (int i = 0; i < rows.size(); i++) {
            SmsItem item = parseSingleRow(rows.get(i));
            if (item != null) {
                items.add(item);
            }
        }
        return items;
    }

    private static void sortRcsItemsByIdAsc(List<RcsItem> items) {
        for (int i = 1; i < items.size(); i++) {
            RcsItem key = items.get(i);
            int j = i - 1;
            while (j >= 0 && items.get(j).rawId > key.rawId) {
                items.set(j + 1, items.get(j));
                j--;
            }
            items.set(j + 1, key);
        }
    }

    private static void sortMmsHeadersByIdAsc(List<MmsHeader> items) {
        for (int i = 1; i < items.size(); i++) {
            MmsHeader key = items.get(i);
            int j = i - 1;
            while (j >= 0 && items.get(j).rawId > key.rawId) {
                items.set(j + 1, items.get(j));
                j--;
            }
            items.set(j + 1, key);
        }
    }

    private static void sortMmsPartItemsByIdAsc(List<MmsPartItem> items) {
        for (int i = 1; i < items.size(); i++) {
            MmsPartItem key = items.get(i);
            int j = i - 1;
            while (j >= 0 && items.get(j).partId > key.partId) {
                items.set(j + 1, items.get(j));
                j--;
            }
            items.set(j + 1, key);
        }
    }

    static boolean isEligibleRcsText(String contentType, String body) {
        if (body == null || body.trim().isEmpty()) {
            return false;
        }
        if (contentType == null) {
            return true;
        }
        String trimmedCt = contentType.trim();
        if (trimmedCt.isEmpty() || "null".equalsIgnoreCase(trimmedCt)) {
            return true;
        }
        return trimmedCt.toLowerCase(Locale.US).startsWith("text/plain");
    }

    static long normalizeTimestampMs(long rawDate) {
        if (rawDate > 0L && rawDate < 10_000_000_000L) {
            return rawDate * 1000L;
        }
        return rawDate;
    }

    static String normalizeIncomingAddress(String raw) {
        if (raw == null) {
            return "";
        }
        String s = raw.trim();
        if (s.isEmpty() || "NULL".equalsIgnoreCase(s) || "insert-address-token".equalsIgnoreCase(s)) {
            return "";
        }
        boolean stripped;
        do {
            stripped = false;
            String lower = s.toLowerCase(Locale.US);
            if (lower.startsWith("tel:")) {
                s = s.substring(4).trim();
                stripped = true;
            } else if (lower.startsWith("sip:")) {
                s = s.substring(4).trim();
                stripped = true;
            }
        } while (stripped);

        int semi = s.indexOf(';');
        if (semi >= 0) {
            s = s.substring(0, semi).trim();
        }
        int at = s.indexOf('@');
        if (at >= 0) {
            s = s.substring(0, at).trim();
        }
        if (s.isEmpty() || "NULL".equalsIgnoreCase(s) || "insert-address-token".equalsIgnoreCase(s)) {
            return "";
        }
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')) {
                return s;
            }
        }
        String digits = sanitizePhoneNumber(s);
        return digits.isEmpty() ? s : digits;
    }

    static boolean shouldSkipAndAdvanceEmptyMms(Map<Long, Integer> pendingRetries, long rawId) {
        Long key = Long.valueOf(rawId);
        Integer existing = pendingRetries.get(key);
        int count = existing != null ? existing.intValue() : 0;
        if (count >= MAX_MMS_EMPTY_BODY_RETRIES) {
            pendingRetries.remove(key);
            return true;
        }
        pendingRetries.put(key, Integer.valueOf(count + 1));
        return false;
    }

    private static void prunePendingMmsRetries(Map<Long, Integer> pendingRetries, long lastSeenIdExclusive) {
        Iterator<Map.Entry<Long, Integer>> it = pendingRetries.entrySet().iterator();
        while (it.hasNext()) {
            Map.Entry<Long, Integer> entry = it.next();
            if (entry.getKey().longValue() <= lastSeenIdExclusive) {
                it.remove();
            }
        }
    }

    static boolean isProviderUnavailableOutput(String out) {
        if (out == null) {
            return false;
        }
        return out.contains("Error while accessing provider")
                || out.contains("Unknown URI")
                || out.contains("Could not find provider")
                || out.contains("IllegalArgumentException")
                || out.contains("SQLiteException")
                || out.contains("no such table")
                || out.contains("no such column")
                || out.contains("Permission Denial")
                || out.contains("SecurityException");
    }

    private static boolean isProviderUnavailableThrowable(Throwable t) {
        Throwable cur = t;
        int depth = 0;
        while (cur != null && depth < 8) {
            String clsName = cur.getClass().getName();
            if (clsName.contains("IllegalArgumentException")
                    || clsName.contains("SQLiteException")
                    || clsName.contains("SecurityException")) {
                return true;
            }
            String msg = cur.getMessage();
            if (msg != null && isProviderUnavailableOutput(msg)) {
                return true;
            }
            cur = cur.getCause();
            depth++;
        }
        return false;
    }

    private static void sortItemsByIdAsc(List<SmsItem> items) {
        for (int i = 1; i < items.size(); i++) {
            SmsItem key = items.get(i);
            int j = i - 1;
            while (j >= 0 && items.get(j).id > key.id) {
                items.set(j + 1, items.get(j));
                j--;
            }
            items.set(j + 1, key);
        }
    }

    private SmsItem parseSingleRow(String rowText) {
        if (rowText == null || rowText.isEmpty()) {
            return null;
        }
        int bodyMarker = rowText.indexOf(", body=");
        String head = bodyMarker >= 0 ? rowText.substring(0, bodyMarker) : rowText;
        String body = bodyMarker >= 0 ? rowText.substring(bodyMarker + 7) : "";
        if ("NULL".equals(body)) {
            body = "";
        }

        long id = parseLongField(head, "_id=", -1L);
        if (id < 0L) {
            return null;
        }
        String address = parseStringField(head, "address=");
        long dateMs = parseLongField(head, "date=", 0L);
        String contactName = resolveContactNameSafe(address);
        return new SmsItem(id, address, body, dateMs, contactName);
    }

    private static long parseLongField(String head, String key, long fallback) {
        String val = parseStringField(head, key);
        if (val.isEmpty()) {
            return fallback;
        }
        try {
            return Long.parseLong(val);
        } catch (NumberFormatException ignored) {
            return fallback;
        }
    }

    private static String parseStringField(String head, String key) {
        if (head == null || key == null || key.isEmpty()) {
            return "";
        }
        int from = 0;
        int idx = -1;
        while (true) {
            int pos = head.indexOf(key, from);
            if (pos < 0) {
                return "";
            }
            if (pos == 0 || (pos >= 2 && head.charAt(pos - 2) == ',' && head.charAt(pos - 1) == ' ')) {
                idx = pos;
                break;
            }
            from = pos + 1;
        }
        int start = idx + key.length();
        int end = head.indexOf(", ", start);
        String raw = (end < 0 ? head.substring(start) : head.substring(start, end)).trim();
        if ("NULL".equals(raw) || "null".equals(raw)) {
            return "";
        }
        return raw;
    }

    private String resolveContactNameSafe(String address) {
        if (telecom == null || address == null || address.isEmpty()) {
            return "";
        }
        try {
            String resolved = telecom.resolveContactName(address);
            return resolved != null ? resolved : "";
        } catch (Throwable ignored) {
            return "";
        }
    }

    public static boolean ensureTelephonyServiceManagerInitialized() {
        if (isTelephonyServiceManagerReady()) {
            return true;
        }
        try {
            Class<?> initializerClass = Class.forName("android.telephony.TelephonyFrameworkInitializer");
            Class<?> managerClass = Class.forName("android.os.TelephonyServiceManager");
            Constructor<?> ctor = managerClass.getDeclaredConstructor();
            ctor.setAccessible(true);
            Object mgr = ctor.newInstance();
            Method setter = initializerClass.getMethod("setTelephonyServiceManager", managerClass);
            setter.invoke(null, mgr);
        } catch (Throwable ignored) {
        }
        return isTelephonyServiceManagerReady();
    }

    public static boolean isTelephonyServiceManagerReady() {
        try {
            Class<?> initializerClass = Class.forName("android.telephony.TelephonyFrameworkInitializer");
            Method getter = initializerClass.getMethod("getTelephonyServiceManager");
            return getter.invoke(null) != null;
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static Object getISmsService() {
        return getBinderInterface("isms", "com.android.internal.telephony.ISms$Stub");
    }

    private static Object getIMmsService() {
        return getBinderInterface("imms", "com.android.internal.telephony.IMms$Stub");
    }

    private static Object getBinderInterface(String serviceName, String stubClassName) {
        try {
            Class<?> sm = Class.forName("android.os.ServiceManager");
            Method getService = sm.getMethod("getService", String.class);
            IBinder binder = (IBinder) getService.invoke(null, serviceName);
            if (binder == null) {
                return null;
            }
            Class<?> stub = Class.forName(stubClassName);
            Method asInterface = stub.getMethod("asInterface", IBinder.class);
            return asInterface.invoke(null, binder);
        } catch (Throwable ignored) {
            return null;
        }
    }

    private int resolveDefaultSmsSubId() {
        try {
            int subId = SubscriptionManager.getDefaultSmsSubscriptionId();
            if (subId >= 0 && SubscriptionManager.isValidSubscriptionId(subId)) {
                return subId;
            }
        } catch (Throwable ignored) {
        }

        String dump = DeviceInspector.exec(3000, "dumpsys", "isub");
        if (dump == null || dump.trim().isEmpty() || dump.startsWith("ERROR:")) {
            dump = DeviceInspector.exec(3000, "su", "-c", "dumpsys isub");
        }
        int parsed = DeviceInspector.parseFirstInt(dump, "defaultSmsSubId=", -1);
        if (parsed >= 0) {
            return parsed;
        }
        parsed = DeviceInspector.parseFirstInt(dump, "defaultSubId=", -1);
        return parsed >= 0 ? parsed : -1;
    }

    private String resolveCallingPackage() {
        if (context != null) {
            try {
                String opPkg = context.getOpPackageName();
                if (opPkg != null && !opPkg.trim().isEmpty()) {
                    return opPkg.trim();
                }
            } catch (Throwable ignored) {
            }
            try {
                String pkg = context.getPackageName();
                if (pkg != null && !pkg.trim().isEmpty()) {
                    return pkg.trim();
                }
            } catch (Throwable ignored) {
            }
        }
        return "com.android.shell";
    }

    private SmsManager resolveSmsManager(int subId) {
        boolean validSubId = subId >= 0;
        if (validSubId) {
            try {
                validSubId = SubscriptionManager.isValidSubscriptionId(subId);
            } catch (Throwable ignored) {
            }
        }

        if (context != null) {
            try {
                SmsManager svc = context.getSystemService(SmsManager.class);
                if (svc != null) {
                    if (validSubId) {
                        try {
                            SmsManager scoped = svc.createForSubscriptionId(subId);
                            if (scoped != null) {
                                return scoped;
                            }
                        } catch (Throwable ignored) {
                        }
                    }
                    return svc;
                }
            } catch (Throwable ignored) {
            }

            if (validSubId) {
                try {
                    Method m = SmsManager.class.getDeclaredMethod(
                            "getSmsManagerForContextAndSubscriptionId",
                            Context.class,
                            int.class);
                    m.setAccessible(true);
                    Object obj = m.invoke(null, context, Integer.valueOf(subId));
                    if (obj instanceof SmsManager) {
                        return (SmsManager) obj;
                    }
                } catch (Throwable ignored) {
                }
            }
        }

        if (validSubId) {
            try {
                SmsManager bySub = SmsManager.getSmsManagerForSubscriptionId(subId);
                if (bySub != null) {
                    return bySub;
                }
            } catch (Throwable ignored) {
            }
        }

        try {
            return SmsManager.getDefault();
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static Charset resolveKoreanCharset() {
        try {
            return Charset.forName("MS949");
        } catch (Throwable ignored) {
        }
        try {
            return Charset.forName("EUC-KR");
        } catch (Throwable ignored) {
        }
        return StandardCharsets.UTF_8;
    }

    static int koreanByteLength(String text) {
        return text == null ? 0 : text.getBytes(KOREAN_SMS_CHARSET).length;
    }

    static String normalizeOutboundText(String text) {
        if (text == null) {
            return "";
        }
        String normalized = text.replace("\r\n", "\n").replace('\r', '\n');
        return trimWhitespace(normalized);
    }

    static boolean fitsSinglePartSms(MessageDivider divider, String normalized) {
        if (normalized == null || normalized.isEmpty()) {
            return false;
        }
        if (normalized.length() > MAX_SINGLE_PART_CHARS) {
            return false;
        }
        if (koreanByteLength(normalized) > MAX_SINGLE_PART_KOREAN_BYTES) {
            return false;
        }
        if (divider != null) {
            ArrayList<String> parts = divider.divide(normalized);
            if (parts == null || parts.size() != 1) {
                return false;
            }
        }
        return true;
    }

    static String classifyOutboundTransport(MessageDivider divider, String text) {
        String normalized = normalizeOutboundText(text);
        if (normalized.isEmpty()) {
            return ROUTE_EMPTY;
        }
        if (koreanByteLength(normalized) > MAX_LMS_KOREAN_BYTES) {
            return ROUTE_TOO_LONG;
        }
        if (fitsSinglePartSms(divider, normalized)) {
            return TRANSPORT_SMS;
        }
        return TRANSPORT_LMS;
    }

    private String sendLmsSingleMessage(
            String dest,
            String text,
            boolean tsmReady,
            int subId,
            SmsManager smsManager) {
        if (context == null) {
            return buildSendErrorJson(dest, 0, TRANSPORT_LMS, "Android Context unavailable for LMS staging");
        }
        if (subId < 0) {
            return buildSendErrorJson(dest, 0, TRANSPORT_LMS, "defaultSmsSubId unavailable");
        }

        Object imms = getIMmsService();
        MatchedIMmsMethod matchedImms = findIMmsSendMethod(imms);
        boolean canUseSmsManager = tsmReady && smsManager != null;
        if ((imms == null || matchedImms == null) && !canUseSmsManager) {
            String err = imms == null
                    ? "IMms binder unavailable"
                    : "No compatible IMms.sendMessage method found";
            return buildSendErrorJson(dest, 0, TRANSPORT_LMS, err);
        }

        byte[] pduBytes = MmsPduBuilder.buildSendReqPdu(dest, text);
        validatePduWithPlatformParser(pduBytes, false);

        StagedMmsPdu staged;
        try {
            staged = stageMmsPdu(context, pduBytes);
        } catch (Throwable t) {
            return buildSendErrorJson(dest, 0, TRANSPORT_LMS, extractErrorMessage(t));
        }

        try {
            Throwable immsFailure = null;
            if (imms != null && matchedImms != null) {
                try {
                    invokeIMmsSendMessage(imms, matchedImms, subId, resolveCallingPackage(), staged.uri);
                    scheduleStagedMmsCleanup(context, staged.id);
                    return buildSendSuccessJson(
                            1,
                            TRANSPORT_LMS,
                            dest,
                            "lms:IMms." + matchedImms.method.getName());
                } catch (Throwable t) {
                    immsFailure = unwrapInvocationError(t);
                }
            }

            if (canUseSmsManager) {
                smsManager.sendMultimediaMessage(context, staged.uri, null, null, null);
                scheduleStagedMmsCleanup(context, staged.id);
                return buildSendSuccessJson(
                        1,
                        TRANSPORT_LMS,
                        dest,
                        "lms:SmsManager.sendMultimediaMessage");
            }

            if (immsFailure != null) {
                throw immsFailure;
            }
            throw new IllegalStateException("No LMS transport succeeded");
        } catch (Throwable t) {
            deleteStagedMmsPduQuietly(context, staged.id);
            return buildSendErrorJson(dest, 0, TRANSPORT_LMS, extractErrorMessage(t));
        }
    }

    private static StagedMmsPdu stageMmsPdu(Context ctx, byte[] pduBytes) throws Exception {
        Uri collectionUri = Uri.parse(MMS_DRM_URI);
        Uri stagedUri = null;
        long stagedId = -1L;

        try (ExternalMmsProvider mms = ExternalMmsProvider.acquire()) {
            synchronized (MMS_STAGE_LOCK) {
                long now = System.currentTimeMillis();
                if (now <= lastStageTimestampMs) {
                    try {
                        Thread.sleep(2L);
                    } catch (InterruptedException ie) {
                        Thread.currentThread().interrupt();
                    }
                    now = System.currentTimeMillis();
                }
                lastStageTimestampMs = now;

                stagedUri = mms.insert(collectionUri, new ContentValues());
                stagedId = parseUriTrailingId(stagedUri);
                if (stagedUri == null || stagedId <= 0L) {
                    ensureWriteSmsAppOp();
                    now = System.currentTimeMillis();
                    if (now <= lastStageTimestampMs) {
                        try {
                            Thread.sleep(2L);
                        } catch (InterruptedException ie) {
                            Thread.currentThread().interrupt();
                        }
                        now = System.currentTimeMillis();
                    }
                    lastStageTimestampMs = now;
                    stagedUri = mms.insert(collectionUri, new ContentValues());
                    stagedId = parseUriTrailingId(stagedUri);
                }
            }

            if (stagedUri == null || stagedId <= 0L) {
                throw new IllegalStateException("Failed to stage MMS PDU into content://mms/drm: uri=" + stagedUri);
            }

            try {
                writeBytesToExternalProvider(mms, stagedUri, pduBytes);
                byte[] readBack = readAllBytesFromExternalProvider(mms, stagedUri);
                if (!Arrays.equals(pduBytes, readBack)) {
                    throw new IllegalStateException(
                            "Staged MMS PDU read-back mismatch (expected="
                                    + pduBytes.length
                                    + ", actual="
                                    + (readBack != null ? readBack.length : -1)
                                    + ")");
                }
                return new StagedMmsPdu(stagedUri, stagedId);
            } catch (Throwable t) {
                try {
                    mms.delete(collectionUri, "_id=?", new String[] { String.valueOf(stagedId) });
                } catch (Throwable ignored) {
                }
                if (t instanceof Exception) {
                    throw (Exception) t;
                }
                throw new RuntimeException(t);
            }
        }
    }

    private static void writeBytesToExternalProvider(
            ExternalMmsProvider mms,
            Uri uri,
            byte[] data) throws Exception {
        ParcelFileDescriptor pfd = null;
        try {
            try {
                pfd = mms.openFile(uri, "wt");
            } catch (Throwable ignored) {
                pfd = null;
            }
            if (pfd == null) {
                pfd = mms.openFile(uri, "w");
            }
            if (pfd == null) {
                throw new IllegalStateException("openFile(w) returned null for " + uri);
            }
            try (OutputStream out = new ParcelFileDescriptor.AutoCloseOutputStream(pfd)) {
                pfd = null;
                out.write(data);
                out.flush();
            }
        } finally {
            if (pfd != null) {
                try {
                    pfd.close();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private static byte[] readAllBytesFromExternalProvider(
            ExternalMmsProvider mms,
            Uri uri) throws Exception {
        ParcelFileDescriptor pfd = mms.openFile(uri, "r");
        if (pfd == null) {
            throw new IllegalStateException("openFile(r) returned null for " + uri);
        }
        try (InputStream in = new ParcelFileDescriptor.AutoCloseInputStream(pfd)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream(1024);
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) >= 0) {
                if (n > 0) {
                    out.write(buf, 0, n);
                }
            }
            return out.toByteArray();
        }
    }

    private static long parseUriTrailingId(Uri uri) {
        if (uri == null) {
            return -1L;
        }
        try {
            return ContentUris.parseId(uri);
        } catch (Throwable ignored) {
            return -1L;
        }
    }

    private static void ensureWriteSmsAppOp() {
        String out = DeviceInspector.exec(3000, "cmd", "appops", "set", "--uid", "0", "WRITE_SMS", "allow");
        if (out == null || out.startsWith("ERROR:") || out.contains("Unknown")) {
            DeviceInspector.exec(3000, "appops", "set", "--uid", "0", "WRITE_SMS", "allow");
        }
    }

    private static int deleteStagedMmsPdu(Context ctx, long drmId) throws Exception {
        if (drmId <= 0L) {
            return 0;
        }
        try (ExternalMmsProvider mms = ExternalMmsProvider.acquire()) {
            return mms.delete(Uri.parse(MMS_DRM_URI), "_id=?", new String[] { String.valueOf(drmId) });
        }
    }

    private static void deleteStagedMmsPduQuietly(Context ctx, long drmId) {
        try {
            deleteStagedMmsPdu(ctx, drmId);
        } catch (Throwable ignored) {
        }
    }

    private void scheduleStagedMmsCleanup(Context ctx, long drmId) {
        if (ctx == null || drmId <= 0L) {
            return;
        }
        try {
            poller.schedule(new MmsCleanupTask(ctx, drmId), MMS_STAGE_CLEANUP_DELAY_MS, TimeUnit.MILLISECONDS);
        } catch (Throwable ignored) {
        }
    }

    private static String validatePduWithPlatformParser(byte[] pduBytes, boolean requirePlatformParser) {
        Class<?> parserClass;
        try {
            parserClass = Class.forName("com.google.android.mms.pdu.PduParser");
        } catch (ClassNotFoundException cnfe) {
            if (requirePlatformParser) {
                throw new IllegalStateException("Platform PduParser unavailable", cnfe);
            }
            return "";
        }

        try {
            Constructor<?> ctorWithDisp = parserClass.getConstructor(byte[].class, boolean.class);
            Method parseMethod = parserClass.getMethod("parse");

            Object parsedTrue = parseMethod.invoke(ctorWithDisp.newInstance(pduBytes, Boolean.TRUE));
            Object parsedFalse = parseMethod.invoke(ctorWithDisp.newInstance(pduBytes, Boolean.FALSE));
            if (parsedTrue == null || parsedFalse == null) {
                throw new IllegalStateException("PduParser.parse() returned null");
            }
            Class<?> sendReqClass = Class.forName("com.google.android.mms.pdu.SendReq");
            if (!sendReqClass.isInstance(parsedTrue) || !sendReqClass.isInstance(parsedFalse)) {
                throw new IllegalStateException(
                        "Expected SendReq, got " + parsedTrue.getClass().getName());
            }
            Object body = sendReqClass.getMethod("getBody").invoke(parsedTrue);
            if (body == null) {
                throw new IllegalStateException("Parsed SendReq body is null");
            }
            int partsNum = ((Integer) body.getClass().getMethod("getPartsNum").invoke(body)).intValue();
            if (partsNum != 1) {
                throw new IllegalStateException("Expected 1 PDU part, got " + partsNum);
            }
            Object part0 = body.getClass().getMethod("getPart", int.class).invoke(body, Integer.valueOf(0));
            byte[] partData = (byte[]) part0.getClass().getMethod("getData").invoke(part0);
            int charset = ((Integer) part0.getClass().getMethod("getCharset").invoke(part0)).intValue();
            if (charset != 106) {
                throw new IllegalStateException("Expected UTF-8 charset 106, got " + charset);
            }
            if (partData == null) {
                throw new IllegalStateException("Parsed part data is null");
            }
            Object[] toArr = (Object[]) sendReqClass.getMethod("getTo").invoke(parsedTrue);
            if (toArr == null || toArr.length == 0) {
                throw new IllegalStateException("Parsed SendReq has no To recipient");
            }
            String toStr = String.valueOf(toArr[0].getClass().getMethod("getString").invoke(toArr[0]));
            return toStr + "|" + new String(partData, StandardCharsets.UTF_8);
        } catch (Throwable t) {
            Throwable cause = unwrapInvocationError(t);
            if (cause instanceof RuntimeException) {
                throw (RuntimeException) cause;
            }
            throw new IllegalStateException("Platform PduParser validation failed: " + extractErrorMessage(cause), cause);
        }
    }

    public static String verifyLocalLmsPipeline(Context ctx) {
        if (ctx == null) {
            return "{\"ok\":false,\"error\":\"system Context is null\"}";
        }
        long stagedId = -1L;
        try {
            ensureTelephonyServiceManagerInitialized();
            String sample = "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다. 어떤 도움이 필요하신지 편하게 말씀해 주세요.\n온라인 예약: https://example.com/booking";
            String route = classifyOutboundTransport(null, sample);
            if (!TRANSPORT_LMS.equals(route)) {
                return "{\"ok\":false,\"error\":\"expected lms route, got " + route + "\"}";
            }
            byte[] pduBytes = MmsPduBuilder.buildSendReqPdu("010-0000-0000", sample);
            String parsedSummary = validatePduWithPlatformParser(pduBytes, true);
            String expectedSummary = "01000000000|" + sample;
            if (!expectedSummary.equals(parsedSummary)) {
                return "{\"ok\":false,\"error\":\"PduParser round-trip mismatch\"}";
            }

            // Also confirm platform PduComposer accepts the parsed SendReq
            Class<?> parserClass = Class.forName("com.google.android.mms.pdu.PduParser");
            Object sendReq = parserClass.getMethod("parse").invoke(
                    parserClass.getConstructor(byte[].class, boolean.class).newInstance(pduBytes, Boolean.TRUE));
            Class<?> genericPduClass = Class.forName("com.google.android.mms.pdu.GenericPdu");
            Class<?> composerClass = Class.forName("com.google.android.mms.pdu.PduComposer");
            Object composer = composerClass.getConstructor(Context.class, genericPduClass).newInstance(ctx, sendReq);
            byte[] recomposed = (byte[]) composerClass.getMethod("make").invoke(composer);
            if (recomposed == null || recomposed.length == 0) {
                return "{\"ok\":false,\"error\":\"PduComposer.make() returned empty\"}";
            }

            StagedMmsPdu staged = stageMmsPdu(ctx, pduBytes);
            stagedId = staged.id;
            int deleted = deleteStagedMmsPdu(ctx, stagedId);
            stagedId = -1L;

            Object imms = getIMmsService();
            MatchedIMmsMethod immsMethod = findIMmsSendMethod(imms);
            if (imms == null || immsMethod == null) {
                return "{\"ok\":false,\"error\":\"IMms binder or sendMessage method unavailable\"}";
            }

            return "{"
                    + "\"ok\":true,"
                    + "\"route\":" + JsonUtil.quote(route) + ','
                    + "\"korean_bytes\":" + koreanByteLength(sample) + ','
                    + "\"pdu_bytes\":" + pduBytes.length + ','
                    + "\"recomposed_bytes\":" + recomposed.length + ','
                    + "\"staged_id\":" + staged.id + ','
                    + "\"deleted\":" + deleted + ','
                    + "\"imms_method\":" + JsonUtil.quote("IMms." + immsMethod.method.getName() + "(" + immsMethod.argCount + ")")
                    + "}";
        } catch (Throwable t) {
            if (stagedId > 0L) {
                deleteStagedMmsPduQuietly(ctx, stagedId);
            }
            return "{\"ok\":false,\"error\":" + JsonUtil.quote(extractErrorMessage(t)) + "}";
        }
    }

    private static String trimWhitespace(String text) {
        if (text == null || text.isEmpty()) {
            return "";
        }
        int start = 0;
        int end = text.length();
        while (start < end && Character.isWhitespace(text.charAt(start))) {
            start++;
        }
        while (end > start && Character.isWhitespace(text.charAt(end - 1))) {
            end--;
        }
        return text.substring(start, end);
    }

    private static ArrayList<String> divideMessageSafe(SmsManager smsManager, String text) {
        ArrayList<String> parts = null;
        try {
            SmsManager divider = smsManager != null ? smsManager : SmsManager.getDefault();
            if (divider != null) {
                parts = divider.divideMessage(text);
            }
        } catch (Throwable ignored) {
        }
        if (parts == null || parts.isEmpty()) {
            parts = new ArrayList<>();
            parts.add(text);
        }
        return parts;
    }

    private static String sendSingleSmsViaISms(
            Object isms,
            int subId,
            String callingPkg,
            String dest,
            String text) throws Throwable {
        MatchedISmsMethod matched = findSingleSendMethod(isms);
        if (matched == null) {
            throw new IllegalStateException("No compatible ISms single-part send method found");
        }
        invokeISmsSingle(isms, matched, subId, callingPkg, dest, text);
        return matched.method.getName();
    }

    private static MatchedIMmsMethod findIMmsSendMethod(Object imms) {
        Class<?> lookupClass = resolveBinderLookupClass(imms, "com.android.internal.telephony.IMms");
        if (lookupClass == null) {
            return null;
        }
        Method[] methods = lookupClass.getMethods();
        Method m8 = findMethod(
                methods,
                "sendMessage",
                int.class,
                String.class,
                Uri.class,
                String.class,
                Bundle.class,
                PendingIntent.class,
                long.class,
                String.class);
        if (m8 != null) {
            return new MatchedIMmsMethod(m8, 8);
        }
        Method m7 = findMethod(
                methods,
                "sendMessage",
                int.class,
                String.class,
                Uri.class,
                String.class,
                Bundle.class,
                PendingIntent.class,
                long.class);
        if (m7 != null) {
            return new MatchedIMmsMethod(m7, 7);
        }
        Method m6 = findMethod(
                methods,
                "sendMessage",
                int.class,
                String.class,
                Uri.class,
                String.class,
                Bundle.class,
                PendingIntent.class);
        if (m6 != null) {
            return new MatchedIMmsMethod(m6, 6);
        }
        return null;
    }

    private static void invokeIMmsSendMessage(
            Object imms,
            MatchedIMmsMethod matched,
            int subId,
            String callingPkg,
            Uri contentUri) throws Throwable {
        try {
            if (matched.argCount == 8) {
                matched.method.invoke(
                        imms,
                        Integer.valueOf(subId),
                        callingPkg,
                        contentUri,
                        null,
                        null,
                        null,
                        Long.valueOf(0L),
                        null);
            } else if (matched.argCount == 7) {
                matched.method.invoke(
                        imms,
                        Integer.valueOf(subId),
                        callingPkg,
                        contentUri,
                        null,
                        null,
                        null,
                        Long.valueOf(0L));
            } else {
                matched.method.invoke(
                        imms,
                        Integer.valueOf(subId),
                        callingPkg,
                        contentUri,
                        null,
                        null,
                        null);
            }
        } catch (InvocationTargetException ite) {
            throw unwrapInvocationError(ite);
        }
    }

    private static Class<?> resolveBinderLookupClass(Object proxy, String ifaceName) {
        if (proxy == null) {
            return null;
        }
        try {
            Class<?> iface = Class.forName(ifaceName);
            if (iface.isInstance(proxy)) {
                return iface;
            }
        } catch (Throwable ignored) {
        }
        return proxy.getClass();
    }

    private static Class<?> resolveISmsLookupClass(Object isms) {
        return resolveBinderLookupClass(isms, "com.android.internal.telephony.ISms");
    }

    private static MatchedISmsMethod findSingleSendMethod(Object isms) {
        Class<?> lookupClass = resolveISmsLookupClass(isms);
        if (lookupClass == null) {
            return null;
        }
        Method[] methods = lookupClass.getMethods();
        Method m10 = findMethod(
                methods,
                "sendTextForSubscriber",
                int.class,
                String.class,
                String.class,
                String.class,
                String.class,
                String.class,
                PendingIntent.class,
                PendingIntent.class,
                boolean.class,
                long.class);
        if (m10 != null) {
            return new MatchedISmsMethod(m10, 10);
        }
        Method m12 = findMethod(
                methods,
                "sendTextForSubscriberWithOptions",
                int.class,
                String.class,
                String.class,
                String.class,
                String.class,
                String.class,
                PendingIntent.class,
                PendingIntent.class,
                boolean.class,
                int.class,
                boolean.class,
                int.class);
        if (m12 != null) {
            return new MatchedISmsMethod(m12, 12);
        }
        Method m9 = findMethod(
                methods,
                "sendTextForSubscriber",
                int.class,
                String.class,
                String.class,
                String.class,
                String.class,
                String.class,
                PendingIntent.class,
                PendingIntent.class,
                boolean.class);
        if (m9 != null) {
            return new MatchedISmsMethod(m9, 9);
        }
        Method m8 = findMethod(
                methods,
                "sendTextForSubscriber",
                int.class,
                String.class,
                String.class,
                String.class,
                String.class,
                PendingIntent.class,
                PendingIntent.class,
                boolean.class);
        if (m8 != null) {
            return new MatchedISmsMethod(m8, 8);
        }
        return null;
    }

    private static Method findMethod(Method[] methods, String name, Class<?>... expectedParams) {
        for (int i = 0; i < methods.length; i++) {
            Method m = methods[i];
            if (!name.equals(m.getName())) {
                continue;
            }
            Class<?>[] actual = m.getParameterTypes();
            if (actual.length != expectedParams.length) {
                continue;
            }
            boolean match = true;
            for (int j = 0; j < actual.length; j++) {
                if (actual[j] != expectedParams[j]) {
                    match = false;
                    break;
                }
            }
            if (match) {
                try {
                    m.setAccessible(true);
                } catch (Throwable ignored) {
                }
                return m;
            }
        }
        return null;
    }

    private static void invokeISmsSingle(
            Object isms,
            MatchedISmsMethod matched,
            int subId,
            String callingPkg,
            String dest,
            String text) throws Throwable {
        try {
            if (matched.variant == 10) {
                matched.method.invoke(
                        isms,
                        Integer.valueOf(subId),
                        callingPkg,
                        null,
                        dest,
                        null,
                        text,
                        null,
                        null,
                        Boolean.TRUE,
                        Long.valueOf(0L));
            } else if (matched.variant == 12) {
                matched.method.invoke(
                        isms,
                        Integer.valueOf(subId),
                        callingPkg,
                        null,
                        dest,
                        null,
                        text,
                        null,
                        null,
                        Boolean.TRUE,
                        Integer.valueOf(-1),
                        Boolean.FALSE,
                        Integer.valueOf(-1));
            } else if (matched.variant == 9) {
                matched.method.invoke(
                        isms,
                        Integer.valueOf(subId),
                        callingPkg,
                        null,
                        dest,
                        null,
                        text,
                        null,
                        null,
                        Boolean.TRUE);
            } else {
                matched.method.invoke(
                        isms,
                        Integer.valueOf(subId),
                        callingPkg,
                        dest,
                        null,
                        text,
                        null,
                        null,
                        Boolean.TRUE);
            }
        } catch (InvocationTargetException ite) {
            throw unwrapInvocationError(ite);
        }
    }

    private static Throwable unwrapInvocationError(Throwable t) {
        Throwable cur = t;
        while (cur instanceof InvocationTargetException && cur.getCause() != null) {
            cur = cur.getCause();
        }
        return cur;
    }

    private static String extractErrorMessage(Throwable t) {
        Throwable cause = unwrapInvocationError(t);
        String msg = cause != null ? cause.getMessage() : null;
        if (msg == null || msg.trim().isEmpty()) {
            msg = cause != null ? cause.getClass().getSimpleName() : "unknown error";
        }
        return msg;
    }

    static String buildSendSuccessJson(int partsCount, String transport, String dest, String method) {
        return "{"
                + "\"ok\":true,"
                + "\"parts\":" + partsCount + ','
                + "\"transport\":" + JsonUtil.quote(transport) + ','
                + "\"phone_number\":" + JsonUtil.quote(dest) + ','
                + "\"method\":" + JsonUtil.quote(method) + ','
                + "\"error\":null"
                + "}";
    }

    private static String buildSendErrorJson(String dest, int partsCount, String transport, String error) {
        StringBuilder sb = new StringBuilder();
        sb.append('{');
        sb.append("\"ok\":false,");
        sb.append("\"parts\":").append(partsCount).append(',');
        if (transport != null && !transport.isEmpty()) {
            sb.append("\"transport\":").append(JsonUtil.quote(transport)).append(',');
        }
        if (dest != null && !dest.isEmpty()) {
            sb.append("\"phone_number\":").append(JsonUtil.quote(dest)).append(',');
        }
        sb.append("\"error\":").append(JsonUtil.quote(error));
        sb.append('}');
        return sb.toString();
    }

    private static String sanitizePhoneNumber(String raw) {
        if (raw == null) {
            return "";
        }
        String trimmed = raw.trim();
        if (trimmed.isEmpty()) {
            return "";
        }
        StringBuilder sb = new StringBuilder(trimmed.length());
        for (int i = 0; i < trimmed.length(); i++) {
            char c = trimmed.charAt(i);
            if (c >= '0' && c <= '9') {
                sb.append(c);
            } else if (c == '+' && sb.length() == 0) {
                sb.append(c);
            }
        }
        return sb.toString();
    }

    private static String safeNonNull(String val) {
        return val != null ? val : "";
    }

    static String buildSmsReceivedEventJson(SmsItem item) {
        String transport = (item.transport != null && !item.transport.isEmpty())
                ? item.transport
                : TRANSPORT_SMS;
        return "{"
                + "\"event\":\"sms_received\","
                + "\"id\":" + item.id + ','
                + "\"transport\":" + JsonUtil.quote(transport) + ','
                + "\"number\":" + JsonUtil.quote(item.address) + ','
                + "\"contact_name\":" + JsonUtil.quote(item.contactName) + ','
                + "\"body\":" + JsonUtil.quote(item.body) + ','
                + "\"timestamp_ms\":" + item.dateMs
                + "}";
    }
}
