package com.flip4.bridge;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioDeviceInfo;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioTrack;
import android.media.MediaRecorder;

import java.lang.reflect.Method;
import java.text.ParseException;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Calendar;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class TelephonyAudioEngine {

    public static final int SAMPLE_RATE = 16000;
    public static final int NATIVE_UPLINK_SAMPLE_RATE = 48000;
    public static final int MONO_SAMPLES_PER_FRAME = 320;
    public static final int MONO_FRAME_BYTES = 640; // 20ms @ 16kHz 16-bit mono
    public static final int STEREO_FRAME_BYTES = 1280;
    public static final String MODE_TRANSLATION_TX_MUTE = "translation_tx_mute";
    public static final String MODE_SCREEN_CALL = "screen_call";
    public static final String MODE_PLAIN = "plain";
    public static final String DOWNLINK_CH_AUTO_RX = "auto_rx";
    public static final String DOWNLINK_CH_LEFT = "left";
    public static final String DOWNLINK_CH_RIGHT = "right";
    public static final String DOWNLINK_CH_MIX = "mix";
    public static final String ECHO_SUPPRESS_MUTE = "mute_during_uplink";
    public static final String ECHO_SUPPRESS_ATTENUATE = "attenuate";
    public static final String ECHO_SUPPRESS_OFF = "off";
    public static final int DEFAULT_ECHO_GATE_HANGOVER_MS = 350;
    public static final int MIN_ECHO_GATE_HANGOVER_MS = 0;
    public static final int MAX_ECHO_GATE_HANGOVER_MS = 1000;
    private static final double UPLINK_SPEECH_RMS_THRESHOLD = 0.015;
    private static final long AUTO_RX_UPLINK_WINDOW_MS = 350L;
    private static final int AUTO_RX_MIN_FRAMES = 10;
    private static final double AUTO_RX_RATIO_THRESHOLD = 2.0;
    private static final double ECHO_ATTENUATE_GAIN = 0.1;
    private static final int USAGE_CALL_ASSISTANT = 17;
    private static final String TAG_VOICE_TX = "VOICE_TX";

    private static final Pattern PAT_START_OUTPUT = Pattern.compile("startOutput\\(\\)\\s+output\\s+(\\d+)");
    private static final Pattern PAT_AHAL_FLAGS = Pattern.compile("flags_:(0x[0-9a-fA-F]+)");
    private static final Pattern PAT_STREAM_TYPE = Pattern.compile("stream type\\s+(\\d+)");
    private static final Pattern PAT_PAL_ERROR = Pattern.compile(
            "(Pal Stream Open Error.*|Stream create failed.*|Invalid device id.*)");
    private static final Pattern PAT_SIGNAL_HISTORY_LINE = Pattern.compile(
            "^(\\d{2}-\\d{2}\\s+\\d{2}:\\d{2}:\\d{2}\\.\\d{3}):(.*)$");
    private static final Pattern PAT_DB_FLOAT = Pattern.compile("(-?\\d+\\.\\d+)");
    private static final Pattern PAT_IO_HANDLE = Pattern.compile("I/O handle:\\s*(\\d+)");
    private static final Pattern PAT_AUDIO_SOURCE = Pattern.compile("Audio source:\\s*(.+)");
    private static final Pattern PAT_CHANNEL_COUNT = Pattern.compile("Channel count:\\s*(\\d+)");

    public interface DownlinkSink {
        void onDownlinkPcm(byte[] data, int length);
        void onAudioStatusChanged(String statusJson);
    }

    public static final class HttpJsonResponse {
        public final int statusCode;
        public final String reason;
        public final String body;

        public HttpJsonResponse(int statusCode, String reason, String body) {
            this.statusCode = statusCode;
            this.reason = reason;
            this.body = body;
        }
    }

    public static final class AudioParamsRequest {
        public String samsungUplinkMode;
        public Integer voiceTxControlMode;
        public Integer voiceRxControlMode;
        public Boolean callTranslationMode;
        public Boolean screenCall;
        public Boolean micMute;
        public String downlinkChannelMode;
        public String downlinkEchoSuppressMode;
        public Integer echoGateHangoverMs;
    }

    private static final class DownlinkCaptureRunnable implements Runnable {
        private final TelephonyAudioEngine engine;
        private final AudioRecord record;

        DownlinkCaptureRunnable(TelephonyAudioEngine engine, AudioRecord record) {
            this.engine = engine;
            this.record = record;
        }

        @Override
        public void run() {
            engine.runCaptureLoop(record);
        }
    }

    private static final class PcmStats {
        final double rms;
        final int peak;

        PcmStats(double rms, int peak) {
            this.rms = rms;
            this.peak = peak;
        }
    }

    private static final class SignalPowerInfo {
        final String historyLine;
        final Double peakDb;
        final String trackDump;

        SignalPowerInfo(String historyLine, Double peakDb, String trackDump) {
            this.historyLine = historyLine;
            this.peakDb = peakDb;
            this.trackDump = trackDump;
        }
    }

    private static final class InputThreadInfo {
        final String audioSource;
        final int channelCount;

        InputThreadInfo(String audioSource, int channelCount) {
            this.audioSource = audioSource;
            this.channelCount = channelCount;
        }
    }

    private final Context context;
    private final AudioManager audioManager;
    private final DeviceInspector inspector;
    private final Object uplinkLock = new Object();
    private final Object lifecycleLock = new Object();
    private final Object dspLock = new Object();
    private final Object telemetryLock = new Object();
    private final Map<String, String> appliedDspParamMap = new LinkedHashMap<>();

    private final AtomicBoolean streamingRequested = new AtomicBoolean(false);
    private final AtomicBoolean active = new AtomicBoolean(false);
    private final AtomicBoolean deferredUntilActive = new AtomicBoolean(false);
    private final AtomicBoolean testTonePlaying = new AtomicBoolean(false);
    private final AtomicLong downlinkFrames = new AtomicLong(0);
    private final AtomicLong downlinkNonzeroFrames = new AtomicLong(0);
    private final AtomicInteger downlinkPeak = new AtomicInteger(0);
    private final AtomicInteger downlinkLeftPeak = new AtomicInteger(0);
    private final AtomicInteger downlinkRightPeak = new AtomicInteger(0);
    private final AtomicLong uplinkFrames = new AtomicLong(0);
    private final AtomicLong uplinkNonzeroFrames = new AtomicLong(0);
    private final AtomicInteger uplinkPeak = new AtomicInteger(0);
    private final AtomicLong flushCount = new AtomicLong(0);
    private final AtomicLong echoSuppressedFrames = new AtomicLong(0);
    private final AtomicLong lastUplinkSpeechMs = new AtomicLong(0);
    private final AtomicInteger autoRxResetEpoch = new AtomicInteger(0);

    private volatile DownlinkSink activeSink;
    private volatile AudioRecord audioRecord;
    private volatile AudioTrack audioTrack;
    private volatile Thread captureThread;
    private volatile int uplinkChannels = 2;
    private volatile int uplinkSampleRate = SAMPLE_RATE;
    private volatile int uplinkSessionId = 0;
    private volatile int uplinkRoutedDeviceType = -1;
    private volatile int uplinkOutputId = -1;
    private short lastUplinkSample = 0;
    private volatile double uplinkLastRms = 0.0;
    private volatile double uplinkMaxRms = 0.0;
    private volatile double downlinkLastRms = 0.0;
    private volatile double downlinkMaxRms = 0.0;
    private volatile double downlinkLeftLastRms = 0.0;
    private volatile double downlinkLeftMaxRms = 0.0;
    private volatile double downlinkRightLastRms = 0.0;
    private volatile double downlinkRightMaxRms = 0.0;
    private volatile String samsungUplinkMode = MODE_TRANSLATION_TX_MUTE;
    private volatile String downlinkChannelMode = DOWNLINK_CH_AUTO_RX;
    private volatile String downlinkSelectedChannel = "none";
    private volatile String downlinkEchoSuppressMode = ECHO_SUPPRESS_OFF;
    private volatile int echoGateHangoverMs = DEFAULT_ECHO_GATE_HANGOVER_MS;
    private volatile String activeDownlinkSource = "none";
    private volatile String downlinkAudioSource = "none";
    private volatile int downlinkChannelCount = 0;
    private volatile String activeUplinkPath = "none";
    private volatile String lastError = null;
    private volatile String lastDeferReason = null;

    public TelephonyAudioEngine(Context context, AudioManager audioManager, DeviceInspector inspector) {
        this.context = context;
        this.audioManager = audioManager;
        this.inspector = inspector;
    }

    public static byte[] monoToStereo(byte[] mono, int offset, int length) {
        int evenLen = length & ~1;
        byte[] stereo = new byte[evenLen * 2];
        int out = 0;
        for (int i = offset; i < offset + evenLen; i += 2) {
            byte lo = mono[i];
            byte hi = mono[i + 1];
            stereo[out++] = lo;
            stereo[out++] = hi;
            stereo[out++] = lo;
            stereo[out++] = hi;
        }
        return stereo;
    }

    public static byte[] mono16kToStereo48k(byte[] mono, int offset, int length, short prevSample) {
        int evenLen = length & ~1;
        int sampleCount = evenLen / 2;
        byte[] out = new byte[sampleCount * 3 * 4];
        int prev = prevSample;
        int outIdx = 0;
        for (int i = offset; i < offset + evenLen; i += 2) {
            short cur = (short) ((mono[i] & 0xFF) | (mono[i + 1] << 8));
            int c = cur;
            short s0 = (short) ((2 * prev + c) / 3);
            short s1 = (short) ((prev + 2 * c) / 3);
            short s2 = cur;

            outIdx = writeStereoSample(out, outIdx, s0);
            outIdx = writeStereoSample(out, outIdx, s1);
            outIdx = writeStereoSample(out, outIdx, s2);
            prev = c;
        }
        return out;
    }

    private static int writeStereoSample(byte[] dst, int idx, short sample) {
        byte lo = (byte) (sample & 0xFF);
        byte hi = (byte) ((sample >> 8) & 0xFF);
        dst[idx++] = lo;
        dst[idx++] = hi;
        dst[idx++] = lo;
        dst[idx++] = hi;
        return idx;
    }

    public boolean startStreaming(DownlinkSink sink) {
        synchronized (lifecycleLock) {
            this.activeSink = sink;
            streamingRequested.set(true);
            return bindAndStartLocked();
        }
    }

    public void stopStreaming() {
        synchronized (lifecycleLock) {
            streamingRequested.set(false);
            deferredUntilActive.set(false);
            releaseAudioLocked();
        }
    }

    public void onCallActive() {
        synchronized (lifecycleLock) {
            if (streamingRequested.get() && !active.get()) {
                bindAndStartLocked();
            }
        }
    }

    public void onCallEnded() {
        synchronized (lifecycleLock) {
            deferredUntilActive.set(false);
            releaseAudioLocked();
        }
    }

    public static boolean isValidSamsungUplinkMode(String mode) {
        return MODE_TRANSLATION_TX_MUTE.equals(mode)
                || MODE_SCREEN_CALL.equals(mode)
                || MODE_PLAIN.equals(mode);
    }

    public static boolean isValidDownlinkChannelMode(String mode) {
        return DOWNLINK_CH_AUTO_RX.equals(mode)
                || DOWNLINK_CH_LEFT.equals(mode)
                || DOWNLINK_CH_RIGHT.equals(mode)
                || DOWNLINK_CH_MIX.equals(mode);
    }

    public static boolean isValidDownlinkEchoSuppressMode(String mode) {
        return ECHO_SUPPRESS_MUTE.equals(mode)
                || ECHO_SUPPRESS_ATTENUATE.equals(mode)
                || ECHO_SUPPRESS_OFF.equals(mode);
    }

    public static boolean isValidEchoGateHangoverMs(Integer value) {
        return value != null
                && value >= MIN_ECHO_GATE_HANGOVER_MS
                && value <= MAX_ECHO_GATE_HANGOVER_MS;
    }

    private static void mixStereoToMono(byte[] left, byte[] right, byte[] dst, int monoLen) {
        int evenLen = monoLen & ~1;
        for (int i = 0; i < evenLen; i += 2) {
            short l = (short) ((left[i] & 0xFF) | (left[i + 1] << 8));
            short r = (short) ((right[i] & 0xFF) | (right[i + 1] << 8));
            short avg = (short) ((l + r) / 2);
            dst[i] = (byte) (avg & 0xFF);
            dst[i + 1] = (byte) ((avg >> 8) & 0xFF);
        }
    }

    private static void attenuatePcm16(byte[] src, byte[] dst, int length, double gain) {
        int evenLen = length & ~1;
        for (int i = 0; i < evenLen; i += 2) {
            short sample = (short) ((src[i] & 0xFF) | (src[i + 1] << 8));
            int scaled = (int) Math.round(sample * gain);
            if (scaled > 32767) {
                scaled = 32767;
            } else if (scaled < -32768) {
                scaled = -32768;
            }
            short out = (short) scaled;
            dst[i] = (byte) (out & 0xFF);
            dst[i + 1] = (byte) ((out >> 8) & 0xFF);
        }
    }

    private static PcmStats computePcm16Stats(byte[] pcm, int offset, int length) {
        int evenLen = length & ~1;
        if (pcm == null || evenLen <= 0 || offset < 0 || offset + evenLen > pcm.length) {
            return new PcmStats(0.0, 0);
        }
        double sumSq = 0.0;
        int peak = 0;
        int sampleCount = evenLen / 2;
        for (int i = offset; i < offset + evenLen; i += 2) {
            short sample = (short) ((pcm[i] & 0xFF) | (pcm[i + 1] << 8));
            int absSample = sample == Short.MIN_VALUE ? 32767 : Math.abs((int) sample);
            if (absSample > peak) {
                peak = absSample;
            }
            sumSq += (double) sample * (double) sample;
        }
        double rms = sampleCount > 0 ? Math.sqrt(sumSq / sampleCount) / 32768.0 : 0.0;
        return new PcmStats(rms, peak);
    }

    private static byte[] generateSineWaveFrame16kMono(
            int freqHz,
            double amplitude,
            int startSampleIndex,
            int sampleCount) {
        byte[] out = new byte[sampleCount * 2];
        double twoPiFreqOverSr = (2.0 * Math.PI * freqHz) / SAMPLE_RATE;
        double scale = amplitude * 32767.0;
        for (int i = 0; i < sampleCount; i++) {
            double val = Math.sin(twoPiFreqOverSr * (startSampleIndex + i)) * scale;
            int clamped = (int) Math.round(val);
            if (clamped > 32767) {
                clamped = 32767;
            } else if (clamped < -32767) {
                clamped = -32767;
            }
            short sample = (short) clamped;
            out[i * 2] = (byte) (sample & 0xFF);
            out[i * 2 + 1] = (byte) ((sample >> 8) & 0xFF);
        }
        return out;
    }

    private void resetTelemetryCounters() {
        synchronized (telemetryLock) {
            downlinkFrames.set(0);
            downlinkNonzeroFrames.set(0);
            downlinkPeak.set(0);
            downlinkLastRms = 0.0;
            downlinkMaxRms = 0.0;
            downlinkLeftLastRms = 0.0;
            downlinkLeftMaxRms = 0.0;
            downlinkLeftPeak.set(0);
            downlinkRightLastRms = 0.0;
            downlinkRightMaxRms = 0.0;
            downlinkRightPeak.set(0);
            echoSuppressedFrames.set(0);
            lastUplinkSpeechMs.set(0);
            downlinkSelectedChannel = "none";
            autoRxResetEpoch.incrementAndGet();
            uplinkFrames.set(0);
            uplinkNonzeroFrames.set(0);
            uplinkPeak.set(0);
            uplinkLastRms = 0.0;
            uplinkMaxRms = 0.0;
        }
    }

    private void recordDownlinkStereoRawTelemetry(PcmStats leftStats, PcmStats rightStats) {
        synchronized (telemetryLock) {
            downlinkLeftLastRms = leftStats.rms;
            if (leftStats.rms > downlinkLeftMaxRms) {
                downlinkLeftMaxRms = leftStats.rms;
            }
            if (leftStats.peak > downlinkLeftPeak.get()) {
                downlinkLeftPeak.set(leftStats.peak);
            }
            downlinkRightLastRms = rightStats.rms;
            if (rightStats.rms > downlinkRightMaxRms) {
                downlinkRightMaxRms = rightStats.rms;
            }
            if (rightStats.peak > downlinkRightPeak.get()) {
                downlinkRightPeak.set(rightStats.peak);
            }
        }
    }

    private void resetUplinkTelemetryCounters() {
        synchronized (telemetryLock) {
            uplinkFrames.set(0);
            uplinkNonzeroFrames.set(0);
            uplinkPeak.set(0);
            uplinkLastRms = 0.0;
            uplinkMaxRms = 0.0;
        }
    }

    private void recordUplinkTelemetry(PcmStats stats) {
        synchronized (telemetryLock) {
            uplinkFrames.incrementAndGet();
            if (stats.peak > 0) {
                uplinkNonzeroFrames.incrementAndGet();
            }
            uplinkLastRms = stats.rms;
            if (stats.rms > uplinkMaxRms) {
                uplinkMaxRms = stats.rms;
            }
            if (stats.peak > uplinkPeak.get()) {
                uplinkPeak.set(stats.peak);
            }
        }
    }

    private void recordDownlinkTelemetry(PcmStats stats) {
        synchronized (telemetryLock) {
            downlinkFrames.incrementAndGet();
            if (stats.peak > 0) {
                downlinkNonzeroFrames.incrementAndGet();
            }
            downlinkLastRms = stats.rms;
            if (stats.rms > downlinkMaxRms) {
                downlinkMaxRms = stats.rms;
            }
            if (stats.peak > downlinkPeak.get()) {
                downlinkPeak.set(stats.peak);
            }
        }
    }

    private List<String> snapshotAppliedDspParams() {
        synchronized (dspLock) {
            List<String> list = new ArrayList<>();
            for (Map.Entry<String, String> entry : appliedDspParamMap.entrySet()) {
                list.add(entry.getKey() + "=" + entry.getValue());
            }
            return list;
        }
    }

    private void recordAppliedDspParam(String key, String value) {
        synchronized (dspLock) {
            appliedDspParamMap.put(key, value);
        }
    }

    private boolean bindAndStartLocked() {
        releaseAudioLocked();
        resetTelemetryCounters();
        lastError = null;
        lastDeferReason = null;

        AudioDeviceInfo telephonyIn = inspector.findTelephonyDevice(false);
        AudioDeviceInfo telephonyOut = inspector.findTelephonyDevice(true);
        int mode = audioManager != null ? audioManager.getMode() : -1;

        List<String> errors = new ArrayList<>();

        AudioRecord record = null;
        String downlinkSrc = "none";
        int[] sources = new int[] {
                MediaRecorder.AudioSource.VOICE_DOWNLINK,
                MediaRecorder.AudioSource.VOICE_CALL
        };
        String[] sourceNames = new String[] { "VOICE_DOWNLINK(3)", "VOICE_CALL(4)" };
        for (int i = 0; i < sources.length; i++) {
            try {
                AudioRecord candidate = createAudioRecord(sources[i], telephonyIn);
                if (candidate.getState() == AudioRecord.STATE_INITIALIZED) {
                    candidate.startRecording();
                    record = candidate;
                    downlinkSrc = sourceNames[i];
                    break;
                } else {
                    errors.add(sourceNames[i] + ": state=" + candidate.getState());
                    candidate.release();
                }
            } catch (Throwable t) {
                errors.add(sourceNames[i] + ": " + t.getClass().getSimpleName() + ": " + t.getMessage());
            }
        }

        applyModeDspParamsLocked(samsungUplinkMode, errors);

        AudioTrack track = null;
        String uplinkPath = "none";
        int outChannels = 2;
        int outSampleRate = SAMPLE_RATE;

        UplinkSpec[] specs = new UplinkSpec[] {
                new UplinkSpec(
                        "voice_tx_48k_stereo_voice_comm",
                        NATIVE_UPLINK_SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_STEREO,
                        2,
                        AudioAttributes.USAGE_VOICE_COMMUNICATION,
                        TAG_VOICE_TX,
                        "semAddAudioTag",
                        false,
                        false,
                        false),
                new UplinkSpec(
                        "voice_tx_48k_stereo_voice_comm_pref_tx",
                        NATIVE_UPLINK_SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_STEREO,
                        2,
                        AudioAttributes.USAGE_VOICE_COMMUNICATION,
                        TAG_VOICE_TX,
                        "semAddAudioTag",
                        true,
                        false,
                        false),
                new UplinkSpec(
                        "voice_tx_16k_stereo_voice_comm",
                        SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_STEREO,
                        2,
                        AudioAttributes.USAGE_VOICE_COMMUNICATION,
                        TAG_VOICE_TX,
                        "semAddAudioTag",
                        false,
                        false,
                        false),
                new UplinkSpec(
                        "voice_tx_48k_stereo_media",
                        NATIVE_UPLINK_SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_STEREO,
                        2,
                        AudioAttributes.USAGE_MEDIA,
                        TAG_VOICE_TX,
                        "semAddAudioTag",
                        false,
                        false,
                        false),
                new UplinkSpec(
                        "incall_music_16k_stereo_voice_comm_pref_tx",
                        SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_STEREO,
                        2,
                        AudioAttributes.USAGE_VOICE_COMMUNICATION,
                        null,
                        "none",
                        true,
                        false,
                        false),
                new UplinkSpec(
                        "voice_tx_mono_voice_comm",
                        SAMPLE_RATE,
                        AudioFormat.CHANNEL_OUT_MONO,
                        1,
                        AudioAttributes.USAGE_VOICE_COMMUNICATION,
                        null,
                        "none",
                        true,
                        false,
                        false),
        };
        for (UplinkSpec spec : specs) {
            try {
                AudioTrack candidate = createAudioTrack(spec, telephonyOut);
                if (candidate.getState() == AudioTrack.STATE_INITIALIZED) {
                    candidate.play();
                    AudioDeviceInfo routed = candidate.getRoutedDevice();
                    if (routed != null && routed.getType() != AudioDeviceInfo.TYPE_TELEPHONY) {
                        errors.add(spec.name + ": routed_type=" + routed.getType() + " (not TYPE_TELEPHONY)");
                        try {
                            candidate.pause();
                            candidate.flush();
                            candidate.stop();
                        } catch (Throwable ignored) {
                        }
                        candidate.release();
                        continue;
                    }
                    track = candidate;
                    uplinkPath = spec.name;
                    outChannels = spec.channels;
                    outSampleRate = spec.sampleRate;
                    break;
                } else {
                    errors.add(spec.name + ": state=" + candidate.getState());
                    candidate.release();
                }
            } catch (Throwable t) {
                errors.add(spec.name + ": " + t.getClass().getSimpleName() + ": " + t.getMessage());
            }
        }

        if (record == null || track == null) {
            if (record != null) {
                try {
                    record.stop();
                } catch (Throwable ignored) {
                }
                record.release();
            }
            if (track != null) {
                try {
                    track.stop();
                } catch (Throwable ignored) {
                }
                track.release();
            }
            resetDspParamsLocked();
            String joined = String.join("; ", errors);
            lastError = joined;
            if (mode != AudioManager.MODE_IN_CALL) {
                deferredUntilActive.set(true);
                lastDeferReason = "audio_mode=" + mode + " (not MODE_IN_CALL); " + joined;
            }
            notifyStatus();
            return false;
        }

        synchronized (uplinkLock) {
            this.lastUplinkSample = 0;
            this.audioTrack = track;
            this.uplinkChannels = outChannels;
            this.uplinkSampleRate = outSampleRate;
        }
        this.audioRecord = record;
        int trackSessionId = track.getAudioSessionId();
        this.uplinkSessionId = trackSessionId;
        AudioDeviceInfo routed = track.getRoutedDevice();
        this.uplinkRoutedDeviceType = routed != null ? routed.getType() : -1;
        this.activeDownlinkSource = downlinkSrc;
        this.activeUplinkPath = uplinkPath;

        String flingerDump = DeviceInspector.exec(2000, "dumpsys", "media.audio_flinger");
        InputThreadInfo inputInfo = inspectInputThreadForSession(flingerDump, record.getAudioSessionId());
        this.downlinkAudioSource = inputInfo != null && inputInfo.audioSource != null
                ? inputInfo.audioSource
                : downlinkSrc;
        this.downlinkChannelCount = inputInfo != null && inputInfo.channelCount > 0
                ? inputInfo.channelCount
                : record.getChannelCount();
        this.uplinkOutputId = findOutputHandleForSession(flingerDump, trackSessionId);

        this.deferredUntilActive.set(false);
        this.active.set(true);

        startCaptureThreadLocked(record);
        notifyStatus();
        return true;
    }

    private void startCaptureThreadLocked(final AudioRecord record) {
        Thread t = new Thread(new DownlinkCaptureRunnable(this, record), "flip4-downlink-capture");
        t.setDaemon(true);
        t.start();
        this.captureThread = t;
    }

    private void runCaptureLoop(final AudioRecord record) {
        final boolean isStereo = record.getChannelCount() == 2;
        final byte[] readBuf = new byte[isStereo ? STEREO_FRAME_BYTES : MONO_FRAME_BYTES];
        final byte[] leftMono = isStereo ? new byte[MONO_FRAME_BYTES] : null;
        final byte[] rightMono = isStereo ? new byte[MONO_FRAME_BYTES] : null;
        final byte[] mixMono = isStereo ? new byte[MONO_FRAME_BYTES] : null;
        final byte[] attenuatedBuf = new byte[MONO_FRAME_BYTES];
        final byte[] silenceBuf = new byte[MONO_FRAME_BYTES];

        double autoRxLeftRmsSum = 0.0;
        double autoRxRightRmsSum = 0.0;
        int autoRxUplinkFrames = 0;
        String autoRxLockedChannel = null;
        int seenResetEpoch = autoRxResetEpoch.get();

        while (active.get() && !Thread.currentThread().isInterrupted()) {
            try {
                int currentEpoch = autoRxResetEpoch.get();
                if (currentEpoch != seenResetEpoch) {
                    autoRxLeftRmsSum = 0.0;
                    autoRxRightRmsSum = 0.0;
                    autoRxUplinkFrames = 0;
                    autoRxLockedChannel = null;
                    seenResetEpoch = currentEpoch;
                }

                int read = record.read(readBuf, 0, readBuf.length);
                if (read > 0) {
                    long nowMs = System.currentTimeMillis();
                    long lastSpeech = lastUplinkSpeechMs.get();
                    byte[] selectedBuf;
                    PcmStats selectedRawStats;
                    int outLen;

                    if (isStereo) {
                        int alignedBytes = read & ~3;
                        if (alignedBytes <= 0) {
                            continue;
                        }
                        outLen = alignedBytes / 2;
                        int outIdx = 0;
                        for (int i = 0; i < alignedBytes; i += 4) {
                            leftMono[outIdx] = readBuf[i];
                            leftMono[outIdx + 1] = readBuf[i + 1];
                            rightMono[outIdx] = readBuf[i + 2];
                            rightMono[outIdx + 1] = readBuf[i + 3];
                            outIdx += 2;
                        }

                        PcmStats leftStats = computePcm16Stats(leftMono, 0, outLen);
                        PcmStats rightStats = computePcm16Stats(rightMono, 0, outLen);
                        recordDownlinkStereoRawTelemetry(leftStats, rightStats);

                        String chMode = downlinkChannelMode;
                        if (DOWNLINK_CH_LEFT.equals(chMode)) {
                            selectedBuf = leftMono;
                            selectedRawStats = leftStats;
                            downlinkSelectedChannel = DOWNLINK_CH_LEFT;
                        } else if (DOWNLINK_CH_RIGHT.equals(chMode)) {
                            selectedBuf = rightMono;
                            selectedRawStats = rightStats;
                            downlinkSelectedChannel = DOWNLINK_CH_RIGHT;
                        } else if (DOWNLINK_CH_MIX.equals(chMode)) {
                            mixStereoToMono(leftMono, rightMono, mixMono, outLen);
                            selectedBuf = mixMono;
                            selectedRawStats = computePcm16Stats(mixMono, 0, outLen);
                            downlinkSelectedChannel = DOWNLINK_CH_MIX;
                        } else {
                            if (autoRxLockedChannel == null
                                    && lastSpeech > 0L
                                    && (nowMs - lastSpeech) <= AUTO_RX_UPLINK_WINDOW_MS) {
                                autoRxLeftRmsSum += leftStats.rms;
                                autoRxRightRmsSum += rightStats.rms;
                                autoRxUplinkFrames++;
                                if (autoRxUplinkFrames >= AUTO_RX_MIN_FRAMES) {
                                    if (autoRxLeftRmsSum > 0.0
                                            && autoRxLeftRmsSum >= autoRxRightRmsSum * AUTO_RX_RATIO_THRESHOLD) {
                                        autoRxLockedChannel = DOWNLINK_CH_RIGHT;
                                        downlinkSelectedChannel = DOWNLINK_CH_RIGHT;
                                    } else if (autoRxRightRmsSum > 0.0
                                            && autoRxRightRmsSum >= autoRxLeftRmsSum * AUTO_RX_RATIO_THRESHOLD) {
                                        autoRxLockedChannel = DOWNLINK_CH_LEFT;
                                        downlinkSelectedChannel = DOWNLINK_CH_LEFT;
                                    } else {
                                        downlinkSelectedChannel = "identical_both";
                                    }
                                }
                            }
                            if (DOWNLINK_CH_RIGHT.equals(autoRxLockedChannel)) {
                                selectedBuf = rightMono;
                                selectedRawStats = rightStats;
                                downlinkSelectedChannel = DOWNLINK_CH_RIGHT;
                            } else {
                                selectedBuf = leftMono;
                                selectedRawStats = leftStats;
                                if (DOWNLINK_CH_LEFT.equals(autoRxLockedChannel)) {
                                    downlinkSelectedChannel = DOWNLINK_CH_LEFT;
                                }
                            }
                        }
                    } else {
                        outLen = read & ~1;
                        if (outLen <= 0) {
                            continue;
                        }
                        selectedBuf = readBuf;
                        selectedRawStats = computePcm16Stats(readBuf, 0, outLen);
                        downlinkSelectedChannel = "mono";
                    }

                    boolean gateActive = lastSpeech > 0L && (nowMs - lastSpeech) <= echoGateHangoverMs;
                    String suppressMode = downlinkEchoSuppressMode;
                    byte[] sendBuf;
                    PcmStats sendStats;
                    if (gateActive && ECHO_SUPPRESS_MUTE.equals(suppressMode)) {
                        sendBuf = silenceBuf;
                        sendStats = new PcmStats(0.0, 0);
                        echoSuppressedFrames.incrementAndGet();
                    } else if (gateActive && ECHO_SUPPRESS_ATTENUATE.equals(suppressMode)) {
                        attenuatePcm16(selectedBuf, attenuatedBuf, outLen, ECHO_ATTENUATE_GAIN);
                        sendBuf = attenuatedBuf;
                        sendStats = computePcm16Stats(attenuatedBuf, 0, outLen);
                        echoSuppressedFrames.incrementAndGet();
                    } else {
                        sendBuf = selectedBuf;
                        sendStats = selectedRawStats;
                    }

                    recordDownlinkTelemetry(sendStats);
                    DownlinkSink sink = activeSink;
                    if (sink != null) {
                        sink.onDownlinkPcm(sendBuf, outLen);
                    }
                } else if (read < 0) {
                    lastError = "AudioRecord.read returned " + read;
                    break;
                }
            } catch (Throwable ex) {
                lastError = ex.getClass().getSimpleName() + ": " + ex.getMessage();
                break;
            }
        }
    }

    private void releaseAudioLocked() {
        active.set(false);
        testTonePlaying.set(false);
        Thread t = captureThread;
        captureThread = null;
        if (t != null) {
            t.interrupt();
        }
        AudioRecord rec = audioRecord;
        audioRecord = null;
        if (rec != null) {
            try {
                rec.stop();
            } catch (Throwable ignored) {
            }
            try {
                rec.release();
            } catch (Throwable ignored) {
            }
        }
        synchronized (uplinkLock) {
            lastUplinkSample = 0;
            AudioTrack trk = audioTrack;
            audioTrack = null;
            if (trk != null) {
                try {
                    trk.pause();
                    trk.flush();
                    trk.stop();
                } catch (Throwable ignored) {
                }
                try {
                    trk.release();
                } catch (Throwable ignored) {
                }
            }
            uplinkChannels = 2;
            uplinkSampleRate = SAMPLE_RATE;
        }
        uplinkSessionId = 0;
        uplinkRoutedDeviceType = -1;
        uplinkOutputId = -1;
        resetDspParamsLocked();
        activeDownlinkSource = "none";
        downlinkAudioSource = "none";
        downlinkChannelCount = 0;
        activeUplinkPath = "none";
        notifyStatus();
    }

    public int writeUplinkPcm(byte[] monoPcm, int offset, int length) {
        if (testTonePlaying.get()) {
            return 0;
        }
        return writeUplinkPcmInternal(monoPcm, offset, length);
    }

    private int writeUplinkPcmInternal(byte[] monoPcm, int offset, int length) {
        if (!active.get() || length <= 0) {
            return 0;
        }
        int evenLen = length & ~1;
        if (evenLen <= 0) {
            return 0;
        }
        PcmStats stats = computePcm16Stats(monoPcm, offset, evenLen);
        synchronized (uplinkLock) {
            AudioTrack trk = audioTrack;
            if (trk == null || trk.getState() != AudioTrack.STATE_INITIALIZED) {
                return 0;
            }
            byte[] payload;
            int payloadOffset;
            int payloadLength;
            if (uplinkSampleRate == NATIVE_UPLINK_SAMPLE_RATE && uplinkChannels == 2) {
                payload = mono16kToStereo48k(monoPcm, offset, evenLen, lastUplinkSample);
                lastUplinkSample = (short) ((monoPcm[offset + evenLen - 2] & 0xFF)
                        | (monoPcm[offset + evenLen - 1] << 8));
                payloadOffset = 0;
                payloadLength = payload.length;
            } else if (uplinkChannels == 2) {
                payload = monoToStereo(monoPcm, offset, evenLen);
                payloadOffset = 0;
                payloadLength = payload.length;
            } else {
                payload = monoPcm;
                payloadOffset = offset;
                payloadLength = evenLen;
            }
            int written = trk.write(payload, payloadOffset, payloadLength, AudioTrack.WRITE_BLOCKING);
            if (written > 0) {
                if (stats.rms > UPLINK_SPEECH_RMS_THRESHOLD) {
                    lastUplinkSpeechMs.set(System.currentTimeMillis());
                }
                recordUplinkTelemetry(stats);
                if (uplinkRoutedDeviceType <= 0) {
                    AudioDeviceInfo routed = trk.getRoutedDevice();
                    if (routed != null) {
                        uplinkRoutedDeviceType = routed.getType();
                    }
                }
            }
            return written;
        }
    }

    public boolean flushUplink() {
        synchronized (uplinkLock) {
            flushCount.incrementAndGet();
            lastUplinkSample = 0;
            AudioTrack trk = audioTrack;
            if (trk == null || trk.getState() != AudioTrack.STATE_INITIALIZED) {
                return false;
            }
            try {
                trk.pause();
                trk.flush();
                trk.play();
                return true;
            } catch (Throwable t) {
                lastError = "flushUplink: " + t.getMessage();
                return false;
            }
        }
    }

    private void notifyStatus() {
        DownlinkSink sink = activeSink;
        if (sink != null) {
            sink.onAudioStatusChanged(getStatusJson());
        }
    }

    private AudioRecord createAudioRecord(int audioSource, AudioDeviceInfo preferredDevice) {
        AudioRecord stereoRecord = null;
        try {
            stereoRecord = buildAudioRecord(
                    audioSource,
                    AudioFormat.CHANNEL_IN_STEREO,
                    MONO_FRAME_BYTES * 2 * 8,
                    preferredDevice);
            if (stereoRecord.getState() == AudioRecord.STATE_INITIALIZED) {
                return stereoRecord;
            }
        } catch (Throwable ignored) {
        }
        if (stereoRecord != null) {
            try {
                stereoRecord.release();
            } catch (Throwable ignored) {
            }
        }
        return buildAudioRecord(
                audioSource,
                AudioFormat.CHANNEL_IN_MONO,
                MONO_FRAME_BYTES * 8,
                preferredDevice);
    }

    private AudioRecord buildAudioRecord(
            int audioSource,
            int channelMask,
            int minFrameBufBytes,
            AudioDeviceInfo preferredDevice) {
        int minBuf = AudioRecord.getMinBufferSize(
                SAMPLE_RATE,
                channelMask,
                AudioFormat.ENCODING_PCM_16BIT);
        int bufSize = minBuf > 0 ? Math.max(minBuf, minFrameBufBytes) : minFrameBufBytes;
        AudioFormat format = new AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(SAMPLE_RATE)
                .setChannelMask(channelMask)
                .build();
        AudioRecord.Builder builder = new AudioRecord.Builder()
                .setAudioSource(audioSource)
                .setAudioFormat(format)
                .setBufferSizeInBytes(bufSize);
        if (context != null) {
            builder.setContext(context);
        }
        AudioRecord record = builder.build();
        if (preferredDevice != null && record.getState() == AudioRecord.STATE_INITIALIZED) {
            record.setPreferredDevice(preferredDevice);
        }
        return record;
    }

    private AudioTrack createAudioTrack(UplinkSpec spec, AudioDeviceInfo preferredDevice) {
        int minBuf = AudioTrack.getMinBufferSize(
                spec.sampleRate,
                spec.channelMask,
                AudioFormat.ENCODING_PCM_16BIT);
        int frameBytes = (spec.sampleRate / 50) * spec.channels * 2;
        int bufSize = Math.max(minBuf, frameBytes * 2);

        AudioAttributes.Builder attrBuilder = new AudioAttributes.Builder()
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH);
        if (spec.usage == USAGE_CALL_ASSISTANT) {
            applyCallAssistantUsage(attrBuilder);
        } else {
            attrBuilder.setUsage(spec.usage);
        }
        if (spec.audioTag != null && !"none".equals(spec.tagMethod)) {
            applyAudioTag(attrBuilder, spec.audioTag, spec.tagMethod);
        }
        if (spec.setCallRedirection) {
            applyCallRedirectionFlag(attrBuilder);
        }

        AudioFormat format = new AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(spec.sampleRate)
                .setChannelMask(spec.channelMask)
                .build();

        AudioTrack.Builder builder = new AudioTrack.Builder()
                .setAudioAttributes(attrBuilder.build())
                .setAudioFormat(format)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .setBufferSizeInBytes(bufSize);
        if (context != null) {
            builder.setContext(context);
        }
        AudioTrack track = builder.build();
        if (spec.setPreferredTelephony && preferredDevice != null) {
            track.setPreferredDevice(preferredDevice);
        }
        return track;
    }

    private static void applyCallAssistantUsage(AudioAttributes.Builder builder) {
        try {
            Method m = AudioAttributes.Builder.class.getMethod("setSystemUsage", int.class);
            m.invoke(builder, USAGE_CALL_ASSISTANT);
            return;
        } catch (Throwable ignored) {
        }
        builder.setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION);
    }

    private static void applyAudioTag(AudioAttributes.Builder builder, String tag, String tagMethod) {
        if ("semAddAudioTag".equals(tagMethod)) {
            try {
                Method m = AudioAttributes.Builder.class.getMethod("semAddAudioTag", String.class);
                m.invoke(builder, tag);
                return;
            } catch (Throwable ignored) {
            }
        }
        try {
            Method m = AudioAttributes.Builder.class.getMethod("addTag", String.class);
            m.invoke(builder, tag);
        } catch (Throwable ignored) {
        }
    }

    private static void applyCallRedirectionFlag(AudioAttributes.Builder builder) {
        try {
            Method m = AudioAttributes.Builder.class.getMethod("setForCallRedirection");
            m.invoke(builder);
        } catch (Throwable ignored) {
        }
    }

    private String setScreenCallEnabled(boolean enabled) {
        if (audioManager == null) {
            return "AudioManager unavailable";
        }
        try {
            Method m = AudioManager.class.getMethod("semSetScreenCallEnabled", boolean.class);
            m.invoke(audioManager, enabled);
            return null;
        } catch (Throwable firstErr) {
            try {
                Method m2 = AudioManager.class.getMethod("setAudioServiceConfig", String.class);
                m2.invoke(null, "l_screen_call=" + (enabled ? "on" : "off"));
                return null;
            } catch (Throwable secondErr) {
                try {
                    audioManager.setParameters("l_screen_call=" + (enabled ? "on" : "off"));
                    return null;
                } catch (Throwable thirdErr) {
                    return firstErr.getClass().getSimpleName() + ": " + firstErr.getMessage()
                            + " / fallback: " + secondErr.getClass().getSimpleName() + ": " + secondErr.getMessage()
                            + " / setParameters: " + thirdErr.getClass().getSimpleName() + ": " + thirdErr.getMessage();
                }
            }
        }
    }

    private void setAudioParameter(String key, String value, List<String> errors) {
        if (audioManager == null) {
            if (errors != null) {
                errors.add("AudioManager unavailable for " + key + "=" + value);
            }
            return;
        }
        try {
            audioManager.setParameters(key + "=" + value);
            recordAppliedDspParam(key, value);
        } catch (Throwable t) {
            if (errors != null) {
                errors.add("setParameters(" + key + "=" + value + "): " + t.getMessage());
            }
        }
    }

    private void applyModeDspParamsLocked(String mode, List<String> errors) {
        synchronized (dspLock) {
            appliedDspParamMap.clear();
        }
        if (MODE_TRANSLATION_TX_MUTE.equals(mode)) {
            setAudioParameter("l_call_translation_mode", "on", errors);
            setAudioParameter("l_voice_tx_control_mode", "1", errors);
            setAudioParameter("l_voice_rx_control_mode", "1", errors);
        } else if (MODE_SCREEN_CALL.equals(mode)) {
            String err = setScreenCallEnabled(true);
            if (err != null && errors != null) {
                errors.add("setScreenCallEnabled(true): " + err);
            }
            recordAppliedDspParam("l_screen_call", "on");
            setAudioParameter("l_voice_rx_control_mode", "1", errors);
            setAudioParameter("l_voice_tx_control_mode", "1", errors);
        }
    }

    private void resetDspParamsLocked() {
        if (audioManager != null) {
            try {
                audioManager.setParameters("l_voice_tx_control_mode=0");
            } catch (Throwable ignored) {
            }
            try {
                audioManager.setParameters("l_voice_rx_control_mode=0");
            } catch (Throwable ignored) {
            }
            try {
                audioManager.setParameters("l_call_translation_mode=off");
            } catch (Throwable ignored) {
            }
        }
        setScreenCallEnabled(false);
        synchronized (dspLock) {
            appliedDspParamMap.clear();
        }
    }

    public HttpJsonResponse applyAudioParams(TelecomController telecom, AudioParamsRequest req) {
        List<String> errors = new ArrayList<>();
        synchronized (lifecycleLock) {
            if (req.samsungUplinkMode != null) {
                this.samsungUplinkMode = req.samsungUplinkMode;
                if (active.get()) {
                    resetDspParamsLocked();
                    applyModeDspParamsLocked(this.samsungUplinkMode, errors);
                }
            }

            if (req.callTranslationMode != null) {
                setAudioParameter(
                        "l_call_translation_mode",
                        req.callTranslationMode ? "on" : "off",
                        errors);
            }
            if (req.voiceTxControlMode != null) {
                setAudioParameter(
                        "l_voice_tx_control_mode",
                        String.valueOf(req.voiceTxControlMode),
                        errors);
            }
            if (req.voiceRxControlMode != null) {
                setAudioParameter(
                        "l_voice_rx_control_mode",
                        String.valueOf(req.voiceRxControlMode),
                        errors);
            }
            if (req.screenCall != null) {
                String err = setScreenCallEnabled(req.screenCall);
                if (err != null) {
                    errors.add("l_screen_call=" + (req.screenCall ? "on" : "off") + ": " + err);
                } else {
                    recordAppliedDspParam("l_screen_call", req.screenCall ? "on" : "off");
                }
            }
            if (req.micMute != null) {
                if (telecom != null) {
                    telecom.setMute(req.micMute);
                } else if (audioManager != null) {
                    audioManager.setMicrophoneMute(req.micMute);
                } else {
                    errors.add("AudioManager unavailable for mic_mute");
                }
            }
            if (req.downlinkChannelMode != null) {
                this.downlinkChannelMode = req.downlinkChannelMode;
                if (DOWNLINK_CH_AUTO_RX.equals(req.downlinkChannelMode)) {
                    this.downlinkSelectedChannel = "none";
                    autoRxResetEpoch.incrementAndGet();
                }
            }
            if (req.downlinkEchoSuppressMode != null) {
                this.downlinkEchoSuppressMode = req.downlinkEchoSuppressMode;
            }
            if (req.echoGateHangoverMs != null) {
                this.echoGateHangoverMs = req.echoGateHangoverMs;
            }
        }

        String getParamsReadback = "";
        int mode = -1;
        boolean micMuted = false;
        if (audioManager != null) {
            mode = audioManager.getMode();
            micMuted = audioManager.isMicrophoneMute();
            try {
                getParamsReadback = audioManager.getParameters(
                        "l_voice_tx_control_mode;l_voice_rx_control_mode;l_call_translation_mode;l_screen_call");
            } catch (Throwable t) {
                errors.add("getParameters: " + t.getMessage());
            }
        } else {
            errors.add("AudioManager unavailable");
        }

        String flingerDump = DeviceInspector.exec(2000, "dumpsys", "media.audio_flinger");
        String secAudioVoiceJson = parseSecAudioVoiceDumpJson(flingerDump);
        List<String> applied = snapshotAppliedDspParams();

        boolean ok = errors.isEmpty();
        String json = "{"
                + "\"ok\":" + ok + ','
                + "\"samsung_uplink_mode\":" + JsonUtil.quote(samsungUplinkMode) + ','
                + "\"downlink_channel_mode\":" + JsonUtil.quote(downlinkChannelMode) + ','
                + "\"downlink_selected_channel\":" + JsonUtil.quote(downlinkSelectedChannel) + ','
                + "\"downlink_echo_suppress_mode\":" + JsonUtil.quote(downlinkEchoSuppressMode) + ','
                + "\"echo_gate_hangover_ms\":" + echoGateHangoverMs + ','
                + "\"applied_dsp_params\":" + JsonUtil.stringArray(applied) + ','
                + "\"audio_mode\":" + mode + ','
                + "\"mic_muted\":" + micMuted + ','
                + "\"readback\":{"
                + "\"get_parameters\":" + JsonUtil.quote(getParamsReadback) + ','
                + "\"sec_audio_voice\":" + secAudioVoiceJson
                + "},"
                + "\"errors\":" + JsonUtil.stringArray(errors)
                + "}";
        return new HttpJsonResponse(200, "OK", json);
    }

    public HttpJsonResponse playTestTone(int freqHz, int durationMs, double amplitude, boolean allowProbeMode) {
        if (active.get()) {
            return playTestToneOnActiveTrack(freqHz, durationMs, amplitude);
        }
        if (!allowProbeMode) {
            return new HttpJsonResponse(409, "Conflict", "{\"ok\":false,\"error\":\"no_active_call\"}");
        }

        synchronized (lifecycleLock) {
            if (active.get()) {
                return playTestToneOnActiveTrack(freqHz, durationMs, amplitude);
            }
            resetUplinkTelemetryCounters();

            AudioDeviceInfo telephonyOut = inspector.findTelephonyDevice(true);
            UplinkSpec spec = new UplinkSpec(
                    "voice_tx_48k_stereo_voice_comm",
                    NATIVE_UPLINK_SAMPLE_RATE,
                    AudioFormat.CHANNEL_OUT_STEREO,
                    2,
                    AudioAttributes.USAGE_VOICE_COMMUNICATION,
                    TAG_VOICE_TX,
                    "semAddAudioTag",
                    false,
                    false,
                    true);

            long toneStartMs = System.currentTimeMillis();
            String sinceTs = formatLogcatTs(toneStartMs);
            sleepQuietly(10);

            String screenCallErr = setScreenCallEnabled(true);
            sleepQuietly(60);

            AudioTrack candidate = null;
            int sessionId = 0;
            int routedDeviceType = -1;
            int framesWritten = 0;
            int bytesWritten = 0;
            double sumSq = 0.0;
            long totalSamples = 0;
            int maxPeak = 0;
            String err = screenCallErr;
            String flingerDump = "";

            try {
                candidate = createAudioTrack(spec, telephonyOut);
                if (candidate.getState() != AudioTrack.STATE_INITIALIZED) {
                    err = "AudioTrack init failed state=" + candidate.getState();
                } else {
                    sessionId = candidate.getAudioSessionId();
                    candidate.play();
                    synchronized (uplinkLock) {
                        this.lastUplinkSample = 0;
                        this.audioTrack = candidate;
                        this.uplinkChannels = spec.channels;
                        this.uplinkSampleRate = spec.sampleRate;
                    }
                    this.uplinkSessionId = sessionId;
                    this.activeUplinkPath = spec.name;
                    this.testTonePlaying.set(true);
                    this.active.set(true);

                    int numFrames = Math.max(1, (durationMs + 19) / 20);
                    long startNs = System.nanoTime();
                    for (int f = 0; f < numFrames; f++) {
                        byte[] monoFrame = generateSineWaveFrame16kMono(
                                freqHz, amplitude, f * MONO_SAMPLES_PER_FRAME, MONO_SAMPLES_PER_FRAME);
                        PcmStats st = computePcm16Stats(monoFrame, 0, monoFrame.length);
                        int w = writeUplinkPcmInternal(monoFrame, 0, monoFrame.length);
                        if (w > 0) {
                            framesWritten++;
                            bytesWritten += w;
                            if (st.peak > maxPeak) {
                                maxPeak = st.peak;
                            }
                            sumSq += st.rms * st.rms * MONO_SAMPLES_PER_FRAME;
                            totalSamples += MONO_SAMPLES_PER_FRAME;
                        } else if (w < 0) {
                            err = "AudioTrack.write returned " + w;
                            break;
                        }
                        long targetNs = startNs + (f + 1L) * 20_000_000L;
                        long remainingMs = (targetNs - System.nanoTime()) / 1_000_000L;
                        if (remainingMs > 1) {
                            sleepQuietly(remainingMs);
                        }
                    }

                    sleepQuietly(80);
                    flingerDump = DeviceInspector.exec(3000, "dumpsys", "media.audio_flinger");
                    AudioDeviceInfo routed = candidate.getRoutedDevice();
                    if (routed != null) {
                        routedDeviceType = routed.getType();
                    }
                }
            } catch (Throwable t) {
                err = t.getClass().getSimpleName() + ": " + t.getMessage();
            } finally {
                testTonePlaying.set(false);
                active.set(false);
                synchronized (uplinkLock) {
                    if (this.audioTrack == candidate) {
                        this.audioTrack = null;
                    }
                    this.lastUplinkSample = 0;
                    this.uplinkChannels = 2;
                    this.uplinkSampleRate = SAMPLE_RATE;
                }
                if (candidate != null) {
                    try {
                        candidate.pause();
                        candidate.flush();
                        candidate.stop();
                    } catch (Throwable ignored) {
                    }
                    try {
                        candidate.release();
                    } catch (Throwable ignored) {
                    }
                }
                this.activeUplinkPath = "none";
                this.uplinkSessionId = 0;
                this.uplinkRoutedDeviceType = -1;
                this.uplinkOutputId = -1;
                resetDspParamsLocked();
            }

            sleepQuietly(40);
            List<String> logLines = collectAudioProbeLogcat(sinceTs);
            Integer detectedOutputHandle = parseOutputHandleFromLogcat(logLines, sessionId);
            if (detectedOutputHandle == null && !flingerDump.isEmpty() && sessionId > 0) {
                int found = findOutputHandleForSession(flingerDump, sessionId);
                if (found > 0) {
                    detectedOutputHandle = found;
                }
            }
            Integer detectedPalStreamType = parsePalStreamTypeFromLogcat(logLines, detectedOutputHandle);

            SignalPowerInfo sigInfo = parseOutputSignalPower(
                    flingerDump, detectedOutputHandle, sessionId, toneStartMs);
            double overallRms = totalSamples > 0 ? Math.sqrt(sumSq / totalSamples) : 0.0;
            boolean ok = err == null && framesWritten > 0;

            String json = "{"
                    + "\"ok\":" + ok + ','
                    + "\"mode\":\"probe\","
                    + "\"freq_hz\":" + freqHz + ','
                    + "\"duration_ms\":" + durationMs + ','
                    + "\"amplitude\":" + JsonUtil.formatDouble(amplitude, 4) + ','
                    + "\"frames_written\":" + framesWritten + ','
                    + "\"bytes_written\":" + bytesWritten + ','
                    + "\"rms\":" + JsonUtil.formatDouble(overallRms) + ','
                    + "\"peak\":" + maxPeak + ','
                    + "\"active_uplink_path\":" + JsonUtil.quote(spec.name) + ','
                    + "\"routed_device_type\":" + routedDeviceType + ','
                    + "\"output_id\":" + (detectedOutputHandle != null ? detectedOutputHandle : "null") + ','
                    + "\"detected_pal_stream_type\":"
                    + (detectedPalStreamType != null ? detectedPalStreamType : "null") + ','
                    + "\"signal_power_history_line\":" + JsonUtil.quote(sigInfo.historyLine) + ','
                    + "\"signal_power_peak_db\":"
                    + (sigInfo.peakDb != null ? JsonUtil.formatDouble(sigInfo.peakDb, 2) : "null") + ','
                    + "\"uplink_nonzero_frames\":" + uplinkNonzeroFrames.get() + ','
                    + "\"uplink_max_rms\":" + JsonUtil.formatDouble(uplinkMaxRms) + ','
                    + "\"audio_flinger_track_dump\":" + JsonUtil.quote(sigInfo.trackDump) + ','
                    + "\"error\":" + JsonUtil.quote(err)
                    + "}";
            return new HttpJsonResponse(200, "OK", json);
        }
    }

    private HttpJsonResponse playTestToneOnActiveTrack(int freqHz, int durationMs, double amplitude) {
        if (!testTonePlaying.compareAndSet(false, true)) {
            return new HttpJsonResponse(
                    409,
                    "Conflict",
                    "{\"ok\":false,\"error\":\"test_tone_already_playing\"}");
        }
        int numFrames = Math.max(1, (durationMs + 19) / 20);
        int framesWritten = 0;
        int bytesWritten = 0;
        double sumSq = 0.0;
        long totalSamples = 0;
        int maxPeak = 0;
        String err = null;

        try {
            synchronized (uplinkLock) {
                lastUplinkSample = 0;
                AudioTrack trk = audioTrack;
                if (trk != null && trk.getState() == AudioTrack.STATE_INITIALIZED) {
                    try {
                        trk.pause();
                        trk.flush();
                        trk.play();
                    } catch (Throwable ignored) {
                    }
                }
            }

            long startNs = System.nanoTime();
            for (int f = 0; f < numFrames; f++) {
                if (!active.get()) {
                    err = "call_ended_during_test_tone";
                    break;
                }
                byte[] monoFrame = generateSineWaveFrame16kMono(
                        freqHz, amplitude, f * MONO_SAMPLES_PER_FRAME, MONO_SAMPLES_PER_FRAME);
                PcmStats st = computePcm16Stats(monoFrame, 0, monoFrame.length);
                int w = writeUplinkPcmInternal(monoFrame, 0, monoFrame.length);
                if (w > 0) {
                    framesWritten++;
                    bytesWritten += w;
                    if (st.peak > maxPeak) {
                        maxPeak = st.peak;
                    }
                    sumSq += st.rms * st.rms * MONO_SAMPLES_PER_FRAME;
                    totalSamples += MONO_SAMPLES_PER_FRAME;
                } else if (w < 0) {
                    err = "AudioTrack.write returned " + w;
                    break;
                }
                long targetNs = startNs + (f + 1L) * 20_000_000L;
                long remainingMs = (targetNs - System.nanoTime()) / 1_000_000L;
                if (remainingMs > 1) {
                    sleepQuietly(remainingMs);
                }
            }
        } finally {
            testTonePlaying.set(false);
        }

        int outId = uplinkOutputId;
        if (outId <= 0 && uplinkSessionId > 0) {
            String flingerDump = DeviceInspector.exec(2000, "dumpsys", "media.audio_flinger");
            outId = findOutputHandleForSession(flingerDump, uplinkSessionId);
            if (outId > 0) {
                uplinkOutputId = outId;
            }
        }

        double overallRms = totalSamples > 0 ? Math.sqrt(sumSq / totalSamples) : 0.0;
        boolean ok = err == null && framesWritten > 0;
        String json = "{"
                + "\"ok\":" + ok + ','
                + "\"mode\":\"live_call\","
                + "\"freq_hz\":" + freqHz + ','
                + "\"duration_ms\":" + durationMs + ','
                + "\"amplitude\":" + JsonUtil.formatDouble(amplitude, 4) + ','
                + "\"frames_written\":" + framesWritten + ','
                + "\"bytes_written\":" + bytesWritten + ','
                + "\"rms\":" + JsonUtil.formatDouble(overallRms) + ','
                + "\"peak\":" + maxPeak + ','
                + "\"active_uplink_path\":" + JsonUtil.quote(activeUplinkPath) + ','
                + "\"routed_device_type\":" + uplinkRoutedDeviceType + ','
                + "\"output_id\":" + (outId > 0 ? outId : "null") + ','
                + "\"error\":" + JsonUtil.quote(err)
                + "}";
        return new HttpJsonResponse(200, "OK", json);
    }

    public String probeAudioInitialization() {
        AudioDeviceInfo telephonyIn = inspector.findTelephonyDevice(false);
        AudioDeviceInfo telephonyOut = inspector.findTelephonyDevice(true);
        int mode = audioManager != null ? audioManager.getMode() : -1;

        List<String> recordAttempts = new ArrayList<>();
        List<String> trackAttempts = new ArrayList<>();

        AudioRecord activeTestRecord = null;
        String audioFlingerSnippet = "";
        String audioFlingerOutputsSnippet = "";
        String audioPolicyBefore = captureAudioPolicyOutputsSummary();
        String audioPolicyAfter = "";
        boolean screenCallActivated = false;
        boolean screenCallUsed = false;
        String screenCallProbeError = null;
        Double bestOutput77PeakDb = null;
        String bestOutput77HistoryLine = null;

        try {
            int[] sources = new int[] {
                    MediaRecorder.AudioSource.VOICE_DOWNLINK,
                    MediaRecorder.AudioSource.VOICE_CALL
            };
            String[] sourceNames = new String[] { "VOICE_DOWNLINK(3)", "VOICE_CALL(4)" };
            for (int i = 0; i < sources.length; i++) {
                AudioRecord candidate = null;
                boolean kept = false;
                try {
                    candidate = createAudioRecord(sources[i], telephonyIn);
                    int state = candidate.getState();
                    boolean preferredOk = telephonyIn == null || candidate.setPreferredDevice(telephonyIn);
                    String routedName = candidate.getPreferredDevice() != null
                            ? String.valueOf(candidate.getPreferredDevice().getProductName())
                            : null;
                    boolean started = false;
                    String startErr = null;
                    if (state == AudioRecord.STATE_INITIALIZED) {
                        try {
                            candidate.startRecording();
                            started = candidate.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING;
                        } catch (Throwable st) {
                            startErr = st.getClass().getSimpleName() + ": " + st.getMessage();
                        }
                    }
                    recordAttempts.add(buildAttemptJson(
                            sourceNames[i],
                            state == AudioRecord.STATE_INITIALIZED,
                            state,
                            preferredOk,
                            routedName,
                            started,
                            startErr));
                    if (activeTestRecord == null && state == AudioRecord.STATE_INITIALIZED) {
                        activeTestRecord = candidate;
                        kept = true;
                    }
                } catch (Throwable t) {
                    recordAttempts.add(buildErrorAttemptJson(sourceNames[i], t));
                } finally {
                    if (!kept && candidate != null) {
                        try {
                            candidate.stop();
                        } catch (Throwable ignored) {
                        }
                        candidate.release();
                    }
                }
            }

            UplinkSpec[] specs = new UplinkSpec[] {
                    // Baseline in current audio_mode (l_screen_call untouched; runs BEFORE any output 61 errors)
                    new UplinkSpec(
                            "baseline_voice_tx_48k_stereo_voice_comm",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            false,
                            false,
                            false),
                    // Call-accessible output 77 candidates (under MODE_IN_CALL or temporary l_screen_call=on probe)
                    new UplinkSpec(
                            "voice_tx_48k_stereo_voice_comm",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            false,
                            false,
                            true),
                    new UplinkSpec(
                            "voice_tx_16k_stereo_voice_comm",
                            SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            false,
                            false,
                            true),
                    new UplinkSpec(
                            "voice_tx_48k_stereo_voice_comm_pref_tx",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            true,
                            false,
                            true),
                    new UplinkSpec(
                            "voice_tx_48k_stereo_media",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_MEDIA,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            false,
                            false,
                            true),
                    new UplinkSpec(
                            "addtag_voice_tx_48k_stereo_voice_comm",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            TAG_VOICE_TX,
                            "addTag",
                            false,
                            false,
                            true),
                    new UplinkSpec(
                            "no_tag_48k_stereo_voice_comm_pref_tx",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            AudioAttributes.USAGE_VOICE_COMMUNICATION,
                            null,
                            "none",
                            true,
                            false,
                            true),
                    // Negative controls that intentionally route to output 61 (run last so AudioOut_3D retry logs don't pollute output 77 traces)
                    new UplinkSpec(
                            "call_assistant_voice_tx_48k_stereo",
                            NATIVE_UPLINK_SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            USAGE_CALL_ASSISTANT,
                            TAG_VOICE_TX,
                            "semAddAudioTag",
                            true,
                            false,
                            true),
                    new UplinkSpec(
                            "baseline_legacy_call_assistant_16k_stereo",
                            SAMPLE_RATE,
                            AudioFormat.CHANNEL_OUT_STEREO,
                            2,
                            USAGE_CALL_ASSISTANT,
                            null,
                            "none",
                            true,
                            false,
                            false),
            };

            for (UplinkSpec spec : specs) {
                if (spec.requireScreenCallProbe && !screenCallActivated && mode != AudioManager.MODE_IN_CALL) {
                    String err = setScreenCallEnabled(true);
                    if (err == null) {
                        screenCallActivated = true;
                        screenCallUsed = true;
                        sleepQuietly(60);
                    } else if (screenCallProbeError == null) {
                        screenCallProbeError = err;
                    }
                } else if (!spec.requireScreenCallProbe && screenCallActivated) {
                    setScreenCallEnabled(false);
                    screenCallActivated = false;
                    sleepQuietly(60);
                }
                ProbeTrackResult attempt = probeSingleTrackSpec(spec, telephonyOut, screenCallActivated);
                trackAttempts.add(attempt.json);
                if (attempt.outputHandle != null && attempt.outputHandle == 77 && attempt.signalPeakDb != null) {
                    if (bestOutput77PeakDb == null || attempt.signalPeakDb > bestOutput77PeakDb) {
                        bestOutput77PeakDb = attempt.signalPeakDb;
                        bestOutput77HistoryLine = attempt.signalHistoryLine;
                    }
                }
                sleepQuietly(40);
            }

            audioFlingerSnippet = captureAudioFlingerSummary();
            audioFlingerOutputsSnippet = captureAudioFlingerOutputsSummary();
        } finally {
            if (activeTestRecord != null) {
                try {
                    activeTestRecord.stop();
                } catch (Throwable ignored) {
                }
                activeTestRecord.release();
            }
            resetDspParamsLocked();
            audioPolicyAfter = captureAudioPolicyOutputsSummary();
        }

        boolean output77SilenceDetected = bestOutput77PeakDb == null || bestOutput77PeakDb <= -90.0;
        StringBuilder sb = new StringBuilder("{");
        sb.append("\"audio_mode\":").append(mode).append(',');
        sb.append("\"telephony_in_detected\":").append(telephonyIn != null).append(',');
        sb.append("\"telephony_out_detected\":").append(telephonyOut != null).append(',');
        sb.append("\"screen_call_probe_supported\":").append(screenCallProbeError == null).append(',');
        sb.append("\"screen_call_probe_activated\":").append(screenCallUsed).append(',');
        sb.append("\"screen_call_probe_error\":").append(JsonUtil.quote(screenCallProbeError)).append(',');
        sb.append("\"output_77_peak_db\":")
                .append(bestOutput77PeakDb != null ? JsonUtil.formatDouble(bestOutput77PeakDb, 2) : "null")
                .append(',');
        sb.append("\"output_77_signal_power_history_line\":").append(JsonUtil.quote(bestOutput77HistoryLine))
                .append(',');
        sb.append("\"output_77_silence_detected\":").append(output77SilenceDetected).append(',');
        sb.append("\"audio_record_attempts\":[").append(String.join(",", recordAttempts)).append("],");
        sb.append("\"audio_track_attempts\":[").append(String.join(",", trackAttempts)).append("],");
        sb.append("\"audio_policy_before\":").append(JsonUtil.quote(audioPolicyBefore)).append(',');
        sb.append("\"audio_policy_after\":").append(JsonUtil.quote(audioPolicyAfter)).append(',');
        sb.append("\"audio_flinger_outputs_summary\":").append(JsonUtil.quote(audioFlingerOutputsSnippet)).append(',');
        sb.append("\"audio_flinger_summary\":").append(JsonUtil.quote(audioFlingerSnippet)).append(',');
        sb.append("\"dynamic_in_call_binding_enabled\":true,");
        sb.append("\"fallback_transports\":[\"/vendor/bin/agmplay+/vendor/bin/agmcap\", \"bluetooth_hfp_sco\"]");
        sb.append('}');
        return sb.toString();
    }

    private static final class ProbeTrackResult {
        final String json;
        final Integer outputHandle;
        final Double signalPeakDb;
        final String signalHistoryLine;

        ProbeTrackResult(String json, Integer outputHandle, Double signalPeakDb, String signalHistoryLine) {
            this.json = json;
            this.outputHandle = outputHandle;
            this.signalPeakDb = signalPeakDb;
            this.signalHistoryLine = signalHistoryLine;
        }
    }

    private ProbeTrackResult probeSingleTrackSpec(
            UplinkSpec spec, AudioDeviceInfo telephonyOut, boolean screenCallActive) {
        long specStartMs = System.currentTimeMillis();
        String sinceTs = formatLogcatTs(specStartMs);
        sleepQuietly(10);

        AudioTrack candidate = null;
        int state = -1;
        int sessionId = 0;
        boolean preferredOk = !spec.setPreferredTelephony || telephonyOut == null;
        String preferredName = null;
        boolean started = false;
        int bytesWritten = 0;
        int underrunCount = -1;
        int routedDeviceId = -1;
        int routedDeviceType = -1;
        String routedDeviceName = null;
        String err = null;
        String flingerDumpWhilePlaying = "";
        int probeTonePeak = 0;
        double probeToneRms = 0.0;

        try {
            candidate = createAudioTrack(spec, telephonyOut);
            state = candidate.getState();
            sessionId = candidate.getAudioSessionId();
            if (spec.setPreferredTelephony && telephonyOut != null) {
                preferredOk = candidate.setPreferredDevice(telephonyOut);
            }
            AudioDeviceInfo pref = candidate.getPreferredDevice();
            preferredName = pref != null ? String.valueOf(pref.getProductName()) : null;

            if (state == AudioTrack.STATE_INITIALIZED) {
                candidate.play();
                started = candidate.getPlayState() == AudioTrack.PLAYSTATE_PLAYING;

                // 400ms (20 x 20ms) of -12 dBFS (amp ~0.35, 440Hz) sine wave through mono16kToStereo48k path
                int totalFrames = 20;
                short prevSample = 0;
                double sumSq = 0.0;
                long totalMonoSamples = 0;
                long startNs = System.nanoTime();
                long maxBudgetNs = 900_000_000L;
                for (int f = 0; f < totalFrames; f++) {
                    if (System.nanoTime() - startNs > maxBudgetNs) {
                        break;
                    }
                    byte[] monoFrame = generateSineWaveFrame16kMono(
                            440, 0.35, f * MONO_SAMPLES_PER_FRAME, MONO_SAMPLES_PER_FRAME);
                    PcmStats frameStats = computePcm16Stats(monoFrame, 0, monoFrame.length);
                    if (frameStats.peak > probeTonePeak) {
                        probeTonePeak = frameStats.peak;
                    }
                    sumSq += frameStats.rms * frameStats.rms * MONO_SAMPLES_PER_FRAME;
                    totalMonoSamples += MONO_SAMPLES_PER_FRAME;

                    byte[] payload;
                    if (spec.sampleRate == NATIVE_UPLINK_SAMPLE_RATE && spec.channels == 2) {
                        payload = mono16kToStereo48k(monoFrame, 0, monoFrame.length, prevSample);
                        prevSample = (short) ((monoFrame[monoFrame.length - 2] & 0xFF)
                                | (monoFrame[monoFrame.length - 1] << 8));
                    } else if (spec.channels == 2) {
                        payload = monoToStereo(monoFrame, 0, monoFrame.length);
                    } else {
                        payload = monoFrame;
                    }
                    int written = candidate.write(payload, 0, payload.length, AudioTrack.WRITE_BLOCKING);
                    if (written > 0) {
                        bytesWritten += written;
                    } else if (written < 0) {
                        err = "AudioTrack.write returned " + written;
                        break;
                    }
                    long targetNs = startNs + (f + 1L) * 20_000_000L;
                    long remainingMs = (targetNs - System.nanoTime()) / 1_000_000L;
                    if (remainingMs > 1) {
                        sleepQuietly(remainingMs);
                    }
                }
                if (totalMonoSamples > 0) {
                    probeToneRms = Math.sqrt(sumSq / totalMonoSamples);
                }

                sleepQuietly(80);
                flingerDumpWhilePlaying = DeviceInspector.exec(3000, "dumpsys", "media.audio_flinger");

                underrunCount = candidate.getUnderrunCount();
                AudioDeviceInfo routed = candidate.getRoutedDevice();
                if (routed != null) {
                    routedDeviceId = routed.getId();
                    routedDeviceType = routed.getType();
                    routedDeviceName = String.valueOf(routed.getProductName());
                }
            }
        } catch (Throwable t) {
            err = t.getClass().getSimpleName() + ": " + t.getMessage();
        } finally {
            if (candidate != null) {
                try {
                    candidate.pause();
                    candidate.flush();
                    candidate.stop();
                } catch (Throwable ignored) {
                }
                try {
                    candidate.release();
                } catch (Throwable ignored) {
                }
            }
        }

        sleepQuietly(40);
        List<String> logLines = collectAudioProbeLogcat(sinceTs);
        Integer detectedOutputHandle = parseOutputHandleFromLogcat(logLines, sessionId);
        String detectedAhalFlags = parseAhalFlagsFromLogcat(logLines);
        if (detectedOutputHandle == null && !flingerDumpWhilePlaying.isEmpty() && sessionId > 0) {
            int found = findOutputHandleForSession(flingerDumpWhilePlaying, sessionId);
            if (found > 0) {
                detectedOutputHandle = found;
            }
        }
        Integer detectedPalStreamType = parsePalStreamTypeFromLogcat(logLines, detectedOutputHandle);
        boolean voiceTxRedirectLogged = false;
        String palOpenError = null;

        for (String line : logLines) {
            if (line.contains("change Telephony Tx out for play VOICE_TX")) {
                voiceTxRedirectLogged = true;
            }
            if (palOpenError == null) {
                Matcher mPal = PAT_PAL_ERROR.matcher(line);
                if (mPal.find()) {
                    palOpenError = line;
                }
            }
        }

        SignalPowerInfo sigInfo = parseOutputSignalPower(
                flingerDumpWhilePlaying, detectedOutputHandle, sessionId, specStartMs);
        boolean silenceDetected = sigInfo.peakDb == null || sigInfo.peakDb <= -90.0;

        String json = "{"
                + "\"path\":" + JsonUtil.quote(spec.name) + ','
                + "\"sample_rate\":" + spec.sampleRate + ','
                + "\"channels\":" + spec.channels + ','
                + "\"usage\":" + spec.usage + ','
                + "\"audio_tag\":" + JsonUtil.quote(spec.audioTag) + ','
                + "\"tag_method\":" + JsonUtil.quote(spec.tagMethod) + ','
                + "\"set_preferred_telephony\":" + spec.setPreferredTelephony + ','
                + "\"screen_call_probe_active\":" + screenCallActive + ','
                + "\"initialized\":" + (state == AudioTrack.STATE_INITIALIZED) + ','
                + "\"state\":" + state + ','
                + "\"session_id\":" + sessionId + ','
                + "\"set_preferred_device_ok\":" + preferredOk + ','
                + "\"preferred_device_name\":" + JsonUtil.quote(preferredName) + ','
                + "\"started\":" + started + ','
                + "\"bytes_written\":" + bytesWritten + ','
                + "\"probe_tone_rms\":" + JsonUtil.formatDouble(probeToneRms) + ','
                + "\"probe_tone_peak\":" + probeTonePeak + ','
                + "\"underrun_count\":" + underrunCount + ','
                + "\"routed_device_id\":" + routedDeviceId + ','
                + "\"routed_device_type\":" + routedDeviceType + ','
                + "\"routed_device_name\":" + JsonUtil.quote(routedDeviceName) + ','
                + "\"detected_output_handle\":" + (detectedOutputHandle != null ? detectedOutputHandle : "null") + ','
                + "\"detected_ahal_flags\":" + JsonUtil.quote(detectedAhalFlags) + ','
                + "\"detected_pal_stream_type\":" + (detectedPalStreamType != null ? detectedPalStreamType : "null") + ','
                + "\"signal_power_history_line\":" + JsonUtil.quote(sigInfo.historyLine) + ','
                + "\"signal_power_peak_db\":"
                + (sigInfo.peakDb != null ? JsonUtil.formatDouble(sigInfo.peakDb, 2) : "null") + ','
                + "\"silence_detected\":" + silenceDetected + ','
                + "\"voice_tx_redirect_logged\":" + voiceTxRedirectLogged + ','
                + "\"pal_open_error\":" + JsonUtil.quote(palOpenError) + ','
                + "\"logcat_lines\":" + JsonUtil.stringArray(logLines) + ','
                + "\"error\":" + JsonUtil.quote(err)
                + "}";
        return new ProbeTrackResult(json, detectedOutputHandle, sigInfo.peakDb, sigInfo.historyLine);
    }

    private static String formatLogcatTs(long timeMs) {
        SimpleDateFormat fmt = new SimpleDateFormat("MM-dd HH:mm:ss.SSS", Locale.US);
        return fmt.format(new Date(timeMs));
    }

    private static Integer parseOutputHandleFromLogcat(List<String> logLines, int sessionId) {
        Integer firstMatch = null;
        String sessionMarker = sessionId > 0 ? "session " + sessionId : null;
        for (String line : logLines) {
            Matcher mOut = PAT_START_OUTPUT.matcher(line);
            if (mOut.find()) {
                try {
                    int handle = Integer.parseInt(mOut.group(1));
                    if (sessionMarker != null && line.contains(sessionMarker)) {
                        return handle;
                    }
                    if (firstMatch == null) {
                        firstMatch = handle;
                    }
                } catch (NumberFormatException ignored) {
                }
            }
        }
        return firstMatch;
    }

    private static String parseAhalFlagsFromLogcat(List<String> logLines) {
        for (String line : logLines) {
            Matcher mFlags = PAT_AHAL_FLAGS.matcher(line);
            if (mFlags.find()) {
                return mFlags.group(1);
            }
        }
        return null;
    }

    private static Integer parsePalStreamTypeFromLogcat(List<String> logLines, Integer targetOutputHandle) {
        boolean seenStartOutput = targetOutputHandle == null;
        String startMarker = targetOutputHandle != null ? "startOutput() output " + targetOutputHandle : null;
        for (String line : logLines) {
            if (!seenStartOutput && startMarker != null && line.contains(startMarker)) {
                seenStartOutput = true;
                continue;
            }
            if (!seenStartOutput) {
                continue;
            }
            if (targetOutputHandle != null && targetOutputHandle == 77
                    && line.contains("PAL_STREAM_VOICE_CALL_MUSIC(7)")) {
                return 7;
            }
            Matcher mType = PAT_STREAM_TYPE.matcher(line);
            if (mType.find()) {
                try {
                    int val = Integer.parseInt(mType.group(1));
                    if (targetOutputHandle == null || targetOutputHandle != 77 || val == 7) {
                        return val;
                    }
                } catch (NumberFormatException ignored) {
                }
            }
        }
        return null;
    }

    private static List<String> extractLiveThreadBlock(
            String flingerDump,
            String headerPrefix,
            Integer targetIoHandle,
            int sessionId) {
        if (flingerDump == null || flingerDump.isEmpty()) {
            return new ArrayList<>();
        }
        String[] lines = flingerDump.split("\n");
        String sessionToken = sessionId > 0 ? String.valueOf(sessionId) : null;
        List<String> currentBlock = null;

        for (String raw : lines) {
            String trimmed = raw.trim();
            if ("Historical Thread Log".equals(trimmed)) {
                if (currentBlock != null && blockMatches(currentBlock, targetIoHandle, sessionToken)) {
                    return currentBlock;
                }
                break;
            }
            if (!raw.startsWith("-") && (trimmed.startsWith("Output thread ") || trimmed.startsWith("Input thread "))) {
                if (currentBlock != null && blockMatches(currentBlock, targetIoHandle, sessionToken)) {
                    return currentBlock;
                }
                currentBlock = trimmed.startsWith(headerPrefix) ? new ArrayList<>() : null;
                if (currentBlock != null) {
                    currentBlock.add(raw);
                }
            } else if (currentBlock != null) {
                if (raw.startsWith("-")) {
                    continue;
                }
                currentBlock.add(raw);
            }
        }
        if (currentBlock != null && blockMatches(currentBlock, targetIoHandle, sessionToken)) {
            return currentBlock;
        }
        return new ArrayList<>();
    }

    private static boolean blockMatches(List<String> block, Integer targetIoHandle, String sessionToken) {
        if (block.isEmpty()) {
            return false;
        }
        if (targetIoHandle != null) {
            for (String raw : block) {
                Matcher m = PAT_IO_HANDLE.matcher(raw.trim());
                if (m.matches()) {
                    try {
                        if (Integer.parseInt(m.group(1)) == targetIoHandle) {
                            return true;
                        }
                    } catch (NumberFormatException ignored) {
                    }
                }
            }
            return false;
        }
        if (sessionToken != null) {
            boolean inTracks = false;
            for (String raw : block) {
                String trimmed = raw.trim();
                if (trimmed.startsWith("Tracks of which ") || trimmed.startsWith("Active clients")
                        || trimmed.contains("Session")) {
                    inTracks = true;
                } else if (trimmed.startsWith("Effect Chains") || trimmed.startsWith("Local log:")) {
                    inTracks = false;
                }
                if (inTracks) {
                    String[] cols = trimmed.split("\\s+");
                    for (String col : cols) {
                        if (sessionToken.equals(col)) {
                            return true;
                        }
                    }
                }
            }
        }
        return false;
    }

    private static int findOutputHandleForSession(String flingerDump, int sessionId) {
        if (sessionId <= 0) {
            return -1;
        }
        List<String> block = extractLiveThreadBlock(flingerDump, "Output thread ", null, sessionId);
        for (String raw : block) {
            Matcher m = PAT_IO_HANDLE.matcher(raw.trim());
            if (m.matches()) {
                try {
                    return Integer.parseInt(m.group(1));
                } catch (NumberFormatException ignored) {
                }
            }
        }
        return -1;
    }

    private static InputThreadInfo inspectInputThreadForSession(String flingerDump, int sessionId) {
        if (sessionId <= 0) {
            return null;
        }
        List<String> block = extractLiveThreadBlock(flingerDump, "Input thread ", null, sessionId);
        if (block.isEmpty()) {
            return null;
        }
        String audioSource = null;
        int channelCount = 0;
        for (String raw : block) {
            String trimmed = raw.trim();
            if (audioSource == null) {
                Matcher mSrc = PAT_AUDIO_SOURCE.matcher(trimmed);
                if (mSrc.matches()) {
                    audioSource = mSrc.group(1).trim();
                }
            }
            if (channelCount == 0) {
                Matcher mCh = PAT_CHANNEL_COUNT.matcher(trimmed);
                if (mCh.matches()) {
                    try {
                        channelCount = Integer.parseInt(mCh.group(1));
                    } catch (NumberFormatException ignored) {
                    }
                }
            }
        }
        return new InputThreadInfo(audioSource, channelCount);
    }

    private static SignalPowerInfo parseOutputSignalPower(
            String flingerDump,
            Integer targetOutputHandle,
            int sessionId,
            long windowStartMs) {
        if (flingerDump == null || flingerDump.isEmpty() || (targetOutputHandle == null && sessionId <= 0)) {
            return new SignalPowerInfo(null, null, "");
        }
        List<String> block = extractLiveThreadBlock(flingerDump, "Output thread ", targetOutputHandle, sessionId);
        if (block.isEmpty() && targetOutputHandle != null && sessionId > 0) {
            block = extractLiveThreadBlock(flingerDump, "Output thread ", null, sessionId);
        }
        if (block.isEmpty()) {
            return new SignalPowerInfo(null, null, "");
        }

        StringBuilder trackDump = new StringBuilder();
        boolean inTracks = false;
        boolean inSignalHistory = false;
        Double bestPeak = null;
        String bestLine = null;
        Double fallbackPeak = null;
        String fallbackLine = null;

        SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd HH:mm:ss.SSS", Locale.US);
        int year = Calendar.getInstance().get(Calendar.YEAR);
        long nowMs = System.currentTimeMillis();

        for (String raw : block) {
            String trimmed = raw.trim();
            if (trimmed.contains("Tracks of which")) {
                inTracks = true;
                trackDump.append(trimmed);
                continue;
            }
            if (inTracks) {
                if (trimmed.startsWith("0 Effect Chains") || trimmed.contains("Effect Chains")
                        || trimmed.startsWith("Local log:") || trimmed.isEmpty()) {
                    inTracks = false;
                } else {
                    trackDump.append('\n').append(trimmed);
                }
            }

            if (trimmed.startsWith("Signal power history:")) {
                inSignalHistory = true;
                continue;
            }
            if (!inSignalHistory) {
                continue;
            }
            Matcher mLine = PAT_SIGNAL_HISTORY_LINE.matcher(trimmed);
            if (!mLine.matches()) {
                if (trimmed.contains("-|") || trimmed.startsWith("Thread throttle") || trimmed.startsWith("AudioMixer")) {
                    inSignalHistory = false;
                }
                continue;
            }

            String tsStr = mLine.group(1);
            String samplesStr = mLine.group(2);
            int bracketEnd = samplesStr.indexOf(']');
            if (bracketEnd >= 0) {
                samplesStr = samplesStr.substring(0, bracketEnd);
            }
            int sumIdx = samplesStr.indexOf("sum(");
            if (sumIdx >= 0) {
                samplesStr = samplesStr.substring(0, sumIdx);
            }
            samplesStr = samplesStr.replace('[', ' ');

            long tsMs = -1L;
            try {
                Date parsed = sdf.parse(year + "-" + tsStr);
                if (parsed != null) {
                    tsMs = parsed.getTime();
                    if (tsMs > nowMs + 86_400_000L) {
                        Date prevYearParsed = sdf.parse((year - 1) + "-" + tsStr);
                        if (prevYearParsed != null) {
                            tsMs = prevYearParsed.getTime();
                        }
                    }
                }
            } catch (ParseException ignored) {
            }

            Double lineMax = null;
            Matcher mDb = PAT_DB_FLOAT.matcher(samplesStr);
            while (mDb.find()) {
                try {
                    double val = Double.parseDouble(mDb.group(1));
                    if (lineMax == null || val > lineMax) {
                        lineMax = val;
                    }
                } catch (NumberFormatException ignored) {
                }
            }
            if (lineMax == null) {
                continue;
            }

            if (tsMs < 0 || tsMs >= windowStartMs - 150L) {
                if (bestPeak == null || lineMax > bestPeak) {
                    bestPeak = lineMax;
                    bestLine = trimmed;
                }
            } else if (tsMs >= windowStartMs - 650L) {
                if (fallbackPeak == null || lineMax > fallbackPeak) {
                    fallbackPeak = lineMax;
                    fallbackLine = trimmed;
                }
            }
        }

        if (bestPeak == null && fallbackPeak != null) {
            bestPeak = fallbackPeak;
            bestLine = fallbackLine;
        }
        return new SignalPowerInfo(bestLine, bestPeak, trackDump.toString());
    }

    private static String parseSecAudioVoiceDumpJson(String flingerDump) {
        if (flingerDump == null || flingerDump.isEmpty()) {
            return "{}";
        }
        String[] lines = flingerDump.split("\n");
        boolean inSecVoice = false;
        Map<String, String> fields = new LinkedHashMap<>();
        for (String raw : lines) {
            String trimmed = raw.trim();
            if ("SecAudioVoice::Dump".equals(trimmed)) {
                inSecVoice = true;
                continue;
            }
            if (!inSecVoice) {
                continue;
            }
            if (trimmed.isEmpty() || trimmed.endsWith("::Dump") || trimmed.startsWith("AudioFactory::")) {
                break;
            }
            int colon = trimmed.indexOf(':');
            if (colon > 0) {
                String k = trimmed.substring(0, colon).trim();
                String v = trimmed.substring(colon + 1).trim();
                if ("screen_call".equals(k)
                        || "voice_rx_control".equals(k)
                        || "mute_voice".equals(k)
                        || "mode".equals(k)) {
                    fields.put(k, JsonUtil.quote(v));
                }
            }
        }
        return JsonUtil.rawObject(fields);
    }

    private static List<String> collectAudioProbeLogcat(String sinceTs) {
        String raw = DeviceInspector.exec(3000, "logcat", "-d", "-v", "time", "-T", sinceTs);
        List<String> kept = new ArrayList<>();
        for (String line : raw.split("\n")) {
            String trimmed = line.trim();
            if (trimmed.isEmpty()) {
                continue;
            }
            if (trimmed.contains("selectOutput new bestOutput 13")
                    || trimmed.contains("selectOutput new bestOutput 21")
                    || trimmed.contains("getOutput() stream 3 selected devices")) {
                continue;
            }
            if (trimmed.contains("APM_AudioPolicyManager")
                    || trimmed.contains("AHAL: AudioStream")
                    || trimmed.contains("PAL:")
                    || trimmed.contains("StreamInCall")
                    || trimmed.contains("AudioOut_4D")
                    || trimmed.contains("AudioOut_3D")
                    || trimmed.contains("VOICE_TX")
                    || trimmed.contains("INCALL_MUSIC")
                    || trimmed.contains("output 77")
                    || trimmed.contains("output 61")) {
                kept.add(trimmed);
                if (kept.size() >= 80) {
                    break;
                }
            }
        }
        return kept;
    }

    private static void sleepQuietly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }

    private static String captureAudioPolicyOutputsSummary() {
        String dump = DeviceInspector.exec(3000, "dumpsys", "media.audio_policy");
        StringBuilder out = new StringBuilder();
        boolean inTarget = false;
        for (String line : dump.split("\n")) {
            String trimmed = line.trim();
            if (trimmed.contains("I/O handle: 61;") || trimmed.contains("I/O handle: 77;")) {
                inTarget = true;
                if (out.length() > 0) {
                    out.append('\n');
                }
                out.append(trimmed);
                continue;
            }
            if (inTarget) {
                if (trimmed.isEmpty() || trimmed.contains("Port ID:")) {
                    inTarget = false;
                    if (trimmed.contains("I/O handle: 61;") || trimmed.contains("I/O handle: 77;")) {
                        inTarget = true;
                        out.append('\n').append(trimmed);
                    }
                } else {
                    out.append('\n').append("  ").append(trimmed);
                }
            }
        }
        return out.toString();
    }

    private static String captureAudioFlingerOutputsSummary() {
        String dump = DeviceInspector.exec(3000, "dumpsys", "media.audio_flinger");
        StringBuilder out = new StringBuilder();
        String[] lines = dump.split("\n");
        for (int i = 0; i < lines.length; i++) {
            String trimmed = lines[i].trim();
            if ("I/O handle: 61".equals(trimmed) || "I/O handle: 77".equals(trimmed)) {
                if (i > 0 && lines[i - 1].trim().startsWith("Output thread ")) {
                    if (out.length() > 0) {
                        out.append('\n');
                    }
                    out.append(lines[i - 1].trim()).append('\n');
                }
                for (int j = i; j < lines.length; j++) {
                    String sub = lines[j].trim();
                    if (j > i && (sub.startsWith("Output thread ") || sub.startsWith("Input thread "))) {
                        break;
                    }
                    if (sub.startsWith("I/O handle:")
                            || sub.startsWith("Standby:")
                            || sub.startsWith("Sample rate:")
                            || sub.startsWith("Channel count:")
                            || sub.startsWith("HAL buffer size:")
                            || sub.startsWith("Output devices:")
                            || sub.startsWith("Total writes:")
                            || sub.startsWith("Delayed writes:")
                            || sub.startsWith("AudioStreamOut:")
                            || sub.startsWith("Frames written:")) {
                        out.append("  ").append(sub).append('\n');
                    }
                }
            }
        }
        return out.toString().trim();
    }

    private static String captureAudioFlingerSummary() {
        String dump = DeviceInspector.exec(3000, "dumpsys", "media.audio_flinger");
        StringBuilder lines = new StringBuilder();
        int kept = 0;
        for (String line : dump.split("\n")) {
            String trimmed = line.trim();
            if (trimmed.startsWith("Output thread ")
                    || trimmed.startsWith("Input thread ")
                    || trimmed.startsWith("Sample rate:")
                    || trimmed.startsWith("Channel count:")
                    || trimmed.startsWith("Channel mask:")
                    || trimmed.startsWith("Tracks of ")
                    || trimmed.startsWith("Active tracks:")
                    || trimmed.contains("Telephony")
                    || trimmed.contains("VOICE_DOWNLINK")
                    || trimmed.contains("VOICE_CALL")
                    || trimmed.contains("INCALL_MUSIC")
                    || trimmed.contains("CALL_ASSISTANT")) {
                if (lines.length() > 0) {
                    lines.append('\n');
                }
                lines.append(trimmed);
                kept++;
                if (kept >= 60) {
                    break;
                }
            }
        }
        return lines.toString();
    }

    private static String buildAttemptJson(
            String name,
            boolean initialized,
            int state,
            boolean preferredOk,
            String preferredName,
            boolean started,
            String startError) {
        return "{"
                + "\"path\":" + JsonUtil.quote(name) + ','
                + "\"initialized\":" + initialized + ','
                + "\"state\":" + state + ','
                + "\"set_preferred_device_ok\":" + preferredOk + ','
                + "\"preferred_device_name\":" + JsonUtil.quote(preferredName) + ','
                + "\"started\":" + started + ','
                + "\"error\":" + JsonUtil.quote(startError)
                + "}";
    }

    private static String buildErrorAttemptJson(String name, Throwable t) {
        return "{"
                + "\"path\":" + JsonUtil.quote(name) + ','
                + "\"initialized\":false,"
                + "\"state\":-1,"
                + "\"set_preferred_device_ok\":false,"
                + "\"preferred_device_name\":null,"
                + "\"started\":false,"
                + "\"error\":" + JsonUtil.quote(t.getClass().getName() + ": " + t.getMessage())
                + "}";
    }

    public String getStatusJson() {
        double upLast;
        double upMax;
        double downLast;
        double downMax;
        double downLeftLast;
        double downLeftMax;
        double downRightLast;
        double downRightMax;
        synchronized (telemetryLock) {
            upLast = uplinkLastRms;
            upMax = uplinkMaxRms;
            downLast = downlinkLastRms;
            downMax = downlinkMaxRms;
            downLeftLast = downlinkLeftLastRms;
            downLeftMax = downlinkLeftMaxRms;
            downRightLast = downlinkRightLastRms;
            downRightMax = downlinkRightMaxRms;
        }
        return "{"
                + "\"active\":" + active.get() + ','
                + "\"streaming_requested\":" + streamingRequested.get() + ','
                + "\"deferred_until_active\":" + deferredUntilActive.get() + ','
                + "\"samsung_uplink_mode\":" + JsonUtil.quote(samsungUplinkMode) + ','
                + "\"downlink_channel_mode\":" + JsonUtil.quote(downlinkChannelMode) + ','
                + "\"downlink_selected_channel\":" + JsonUtil.quote(downlinkSelectedChannel) + ','
                + "\"downlink_echo_suppress_mode\":" + JsonUtil.quote(downlinkEchoSuppressMode) + ','
                + "\"echo_gate_hangover_ms\":" + echoGateHangoverMs + ','
                + "\"echo_suppressed_frames\":" + echoSuppressedFrames.get() + ','
                + "\"applied_dsp_params\":" + JsonUtil.stringArray(snapshotAppliedDspParams()) + ','
                + "\"downlink_source\":" + JsonUtil.quote(activeDownlinkSource) + ','
                + "\"downlink_audio_source\":" + JsonUtil.quote(downlinkAudioSource) + ','
                + "\"downlink_channel_count\":" + downlinkChannelCount + ','
                + "\"uplink_path\":" + JsonUtil.quote(activeUplinkPath) + ','
                + "\"uplink_sample_rate\":" + uplinkSampleRate + ','
                + "\"uplink_channels\":" + uplinkChannels + ','
                + "\"uplink_session_id\":" + uplinkSessionId + ','
                + "\"uplink_output_id\":" + uplinkOutputId + ','
                + "\"uplink_routed_device_type\":" + uplinkRoutedDeviceType + ','
                + "\"downlink_frames\":" + downlinkFrames.get() + ','
                + "\"downlink_nonzero_frames\":" + downlinkNonzeroFrames.get() + ','
                + "\"downlink_last_rms\":" + JsonUtil.formatDouble(downLast) + ','
                + "\"downlink_max_rms\":" + JsonUtil.formatDouble(downMax) + ','
                + "\"downlink_peak\":" + downlinkPeak.get() + ','
                + "\"downlink_left_last_rms\":" + JsonUtil.formatDouble(downLeftLast) + ','
                + "\"downlink_left_max_rms\":" + JsonUtil.formatDouble(downLeftMax) + ','
                + "\"downlink_left_peak\":" + downlinkLeftPeak.get() + ','
                + "\"downlink_right_last_rms\":" + JsonUtil.formatDouble(downRightLast) + ','
                + "\"downlink_right_max_rms\":" + JsonUtil.formatDouble(downRightMax) + ','
                + "\"downlink_right_peak\":" + downlinkRightPeak.get() + ','
                + "\"uplink_frames\":" + uplinkFrames.get() + ','
                + "\"uplink_nonzero_frames\":" + uplinkNonzeroFrames.get() + ','
                + "\"uplink_last_rms\":" + JsonUtil.formatDouble(upLast) + ','
                + "\"uplink_max_rms\":" + JsonUtil.formatDouble(upMax) + ','
                + "\"uplink_peak\":" + uplinkPeak.get() + ','
                + "\"flush_count\":" + flushCount.get() + ','
                + "\"last_error\":" + JsonUtil.quote(lastError) + ','
                + "\"last_defer_reason\":" + JsonUtil.quote(lastDeferReason)
                + "}";
    }

    private static final class UplinkSpec {
        final String name;
        final int sampleRate;
        final int channelMask;
        final int channels;
        final int usage;
        final String audioTag;
        final String tagMethod;
        final boolean setPreferredTelephony;
        final boolean setCallRedirection;
        final boolean requireScreenCallProbe;

        UplinkSpec(
                String name,
                int sampleRate,
                int channelMask,
                int channels,
                int usage,
                String audioTag,
                String tagMethod,
                boolean setPreferredTelephony,
                boolean setCallRedirection,
                boolean requireScreenCallProbe) {
            this.name = name;
            this.sampleRate = sampleRate;
            this.channelMask = channelMask;
            this.channels = channels;
            this.usage = usage;
            this.audioTag = audioTag;
            this.tagMethod = tagMethod;
            this.setPreferredTelephony = setPreferredTelephony;
            this.setCallRedirection = setCallRedirection;
            this.requireScreenCallProbe = requireScreenCallProbe;
        }
    }
}
