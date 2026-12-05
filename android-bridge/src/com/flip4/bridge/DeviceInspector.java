package com.flip4.bridge;

import android.content.ContentResolver;
import android.content.Context;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.os.BatteryManager;
import android.os.Build;
import android.provider.Settings;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileReader;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.TimeUnit;

public final class DeviceInspector {

    private final Context context;
    private final AudioManager audioManager;

    public DeviceInspector(Context context, AudioManager audioManager) {
        this.context = context;
        this.audioManager = audioManager;
    }

    public static String exec(long timeoutMs, String... command) {
        Process process = null;
        try {
            ProcessBuilder pb = new ProcessBuilder(command);
            pb.redirectErrorStream(true);
            process = pb.start();
            StringBuilder sb = new StringBuilder();
            try (BufferedReader reader = new BufferedReader(
                    new InputStreamReader(process.getInputStream(), StandardCharsets.UTF_8))) {
                char[] buf = new char[4096];
                long deadline = System.currentTimeMillis() + timeoutMs;
                while (true) {
                    if (reader.ready()) {
                        int n = reader.read(buf);
                        if (n < 0) {
                            break;
                        }
                        sb.append(buf, 0, n);
                    } else if (!process.isAlive()) {
                        int n = reader.read(buf);
                        while (n > 0) {
                            sb.append(buf, 0, n);
                            n = reader.read(buf);
                        }
                        break;
                    } else if (System.currentTimeMillis() > deadline) {
                        process.destroyForcibly();
                        break;
                    } else {
                        Thread.sleep(15);
                    }
                }
            }
            process.waitFor(Math.max(100, timeoutMs), TimeUnit.MILLISECONDS);
            return sb.toString();
        } catch (Exception e) {
            return "ERROR: " + e.getClass().getSimpleName() + ": " + e.getMessage();
        } finally {
            if (process != null && process.isAlive()) {
                process.destroyForcibly();
            }
        }
    }

    public static String getSystemProperty(String key, String fallback) {
        try {
            Class<?> sp = Class.forName("android.os.SystemProperties");
            Method get = sp.getMethod("get", String.class, String.class);
            Object val = get.invoke(null, key, fallback);
            if (val != null) {
                return val.toString();
            }
        } catch (Exception ignored) {
        }
        String out = exec(2000, "getprop", key).trim();
        return out.isEmpty() ? fallback : out;
    }

    public static String readFileTrimmed(String path) {
        File file = new File(path);
        if (!file.exists()) {
            return null;
        }
        try (BufferedReader br = new BufferedReader(new FileReader(file))) {
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) {
                if (sb.length() > 0) {
                    sb.append('\n');
                }
                sb.append(line.trim());
            }
            return sb.toString();
        } catch (Exception e) {
            return null;
        }
    }

    public AudioDeviceInfo findTelephonyDevice(boolean output) {
        if (audioManager == null) {
            return null;
        }
        int flag = output ? AudioManager.GET_DEVICES_OUTPUTS : AudioManager.GET_DEVICES_INPUTS;
        AudioDeviceInfo[] devices = audioManager.getDevices(flag);
        for (AudioDeviceInfo dev : devices) {
            if (dev.getType() == AudioDeviceInfo.TYPE_TELEPHONY) {
                return dev;
            }
        }
        return null;
    }

    public List<AudioDeviceInfo> findAllTelephonyDevices(boolean output) {
        List<AudioDeviceInfo> result = new ArrayList<>();
        if (audioManager == null) {
            return result;
        }
        int flag = output ? AudioManager.GET_DEVICES_OUTPUTS : AudioManager.GET_DEVICES_INPUTS;
        for (AudioDeviceInfo dev : audioManager.getDevices(flag)) {
            if (dev.getType() == AudioDeviceInfo.TYPE_TELEPHONY) {
                result.add(dev);
            }
        }
        return result;
    }

    public String getTelephonyDevicesJson() {
        if (audioManager == null) {
            return "{\"error\":\"AudioManager unavailable\"}";
        }
        AudioDeviceInfo[] inputs = audioManager.getDevices(AudioManager.GET_DEVICES_INPUTS);
        AudioDeviceInfo[] outputs = audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS);
        StringBuilder sb = new StringBuilder();
        sb.append('{');
        sb.append("\"audio_mode\":").append(audioManager.getMode()).append(',');
        sb.append("\"microphone_muted\":").append(audioManager.isMicrophoneMute()).append(',');
        sb.append("\"total_input_devices\":").append(inputs.length).append(',');
        sb.append("\"total_output_devices\":").append(outputs.length).append(',');
        sb.append("\"telephony_inputs\":").append(devicesToJsonArray(findAllTelephonyDevices(false))).append(',');
        sb.append("\"telephony_outputs\":").append(devicesToJsonArray(findAllTelephonyDevices(true)));
        sb.append('}');
        return sb.toString();
    }

    private String devicesToJsonArray(List<AudioDeviceInfo> devices) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < devices.size(); i++) {
            if (i > 0) {
                sb.append(',');
            }
            AudioDeviceInfo dev = devices.get(i);
            sb.append('{');
            sb.append("\"id\":").append(dev.getId()).append(',');
            sb.append("\"type\":").append(dev.getType()).append(',');
            sb.append("\"product_name\":").append(JsonUtil.quote(String.valueOf(dev.getProductName()))).append(',');
            sb.append("\"address\":").append(JsonUtil.quote(dev.getAddress())).append(',');
            sb.append("\"is_sink\":").append(dev.isSink()).append(',');
            sb.append("\"is_source\":").append(dev.isSource()).append(',');
            sb.append("\"sample_rates\":").append(JsonUtil.intArray(dev.getSampleRates())).append(',');
            sb.append("\"channel_counts\":").append(JsonUtil.intArray(dev.getChannelCounts())).append(',');
            sb.append("\"encodings\":").append(JsonUtil.intArray(dev.getEncodings()));
            sb.append('}');
        }
        sb.append(']');
        return sb.toString();
    }

    public String getBatteryInfoJson() {
        int level = -1;
        int status = -1;
        boolean charging = false;
        if (context != null) {
            try {
                BatteryManager bm = (BatteryManager) context.getSystemService(Context.BATTERY_SERVICE);
                if (bm != null) {
                    level = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY);
                    status = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_STATUS);
                    charging = bm.isCharging();
                }
            } catch (Exception ignored) {
            }
        }

        String dump = exec(3000, "dumpsys", "battery");
        int dumpLevel = parseFirstInt(dump, "level:", level);
        int protectMode = parseFirstInt(dump, "mProtectBatteryMode:", -1);
        int protectThreshold = parseFirstInt(dump, "mProtectionThreshold:", -1);
        String fullCapEnable = parseLineValue(dump, "mFullCapacityEnable:");
        boolean adaptiveProtect = dump.contains("[Battery Adaptive Protect Mode]");

        String settingProtect = getGlobalSetting("protect_battery");
        String settingThresh = getGlobalSetting("battery_protection_threshold");
        String settingRecharge = getGlobalSetting("battery_protection_recharge_level");
        String sysfsFullCap = readFileTrimmed("/sys/class/power_supply/battery/batt_full_capacity");

        StringBuilder sb = new StringBuilder("{");
        sb.append("\"level\":").append(dumpLevel).append(',');
        sb.append("\"status\":").append(status).append(',');
        sb.append("\"charging\":").append(charging).append(',');
        sb.append("\"protect_battery\":").append(JsonUtil.quote(settingProtect)).append(',');
        sb.append("\"battery_protection_threshold\":").append(JsonUtil.quote(settingThresh)).append(',');
        sb.append("\"battery_protection_recharge_level\":").append(JsonUtil.quote(settingRecharge)).append(',');
        sb.append("\"batt_full_capacity\":").append(JsonUtil.quote(sysfsFullCap)).append(',');
        sb.append("\"dumpsys_protect_mode\":").append(protectMode).append(',');
        sb.append("\"dumpsys_protection_threshold\":").append(protectThreshold).append(',');
        sb.append("\"dumpsys_full_capacity_enable\":").append(JsonUtil.quote(fullCapEnable)).append(',');
        sb.append("\"adaptive_protect_mode\":").append(adaptiveProtect);
        sb.append('}');
        return sb.toString();
    }

    private String getGlobalSetting(String key) {
        if (context != null) {
            try {
                ContentResolver cr = context.getContentResolver();
                String val = Settings.Global.getString(cr, key);
                if (val != null) {
                    return val;
                }
            } catch (Exception ignored) {
            }
        }
        String out = exec(2000, "settings", "get", "global", key).trim();
        return "null".equals(out) ? null : out;
    }

    public String getSimInfoJson() {
        String dump = exec(3000, "dumpsys", "telephony.registry");
        String phone0 = extractPhone0Section(dump);

        String operator = extractRegexGroup(phone0, "mOperatorAlphaLong=([^,\\s}]+)");
        String voiceReg = extractRegexGroup(phone0, "mVoiceRegState=([0-9]+\\([^)]+\\)|[0-9]+)");
        String dataReg = extractRegexGroup(phone0, "mDataRegState=([0-9]+\\([^)]+\\)|[0-9]+)");
        String voiceTech = extractRegexGroup(phone0, "getRilVoiceRadioTechnology=([0-9]+\\([^)]+\\)|[0-9]+)");
        String voiceAvail = extractRegexGroup(phone0, "IsVoiceCallAvailable=([^,\\s}]+)");
        int callState = parseFirstInt(phone0, "mCallState=", -1);

        boolean simReady = operator != null && !operator.isEmpty() && !"null".equals(operator);

        StringBuilder sb = new StringBuilder("{");
        sb.append("\"sim_ready\":").append(simReady).append(',');
        sb.append("\"operator\":").append(JsonUtil.quote(operator)).append(',');
        sb.append("\"voice_reg_state\":").append(JsonUtil.quote(voiceReg)).append(',');
        sb.append("\"data_reg_state\":").append(JsonUtil.quote(dataReg)).append(',');
        sb.append("\"voice_radio_tech\":").append(JsonUtil.quote(voiceTech)).append(',');
        sb.append("\"voice_call_available\":").append(JsonUtil.quote(voiceAvail)).append(',');
        sb.append("\"telephony_call_state\":").append(callState);
        sb.append('}');
        return sb.toString();
    }

    public static String extractPhone0Section(String dump) {
        if (dump == null) {
            return "";
        }
        int start = dump.indexOf("Phone Id=0");
        if (start < 0) {
            return dump;
        }
        int end = dump.indexOf("Phone Id=1", start);
        if (end < 0) {
            return dump.substring(start);
        }
        return dump.substring(start, end);
    }

    public static int parseFirstInt(String text, String prefix, int fallback) {
        if (text == null) {
            return fallback;
        }
        int idx = text.indexOf(prefix);
        if (idx < 0) {
            return fallback;
        }
        int i = idx + prefix.length();
        while (i < text.length() && Character.isWhitespace(text.charAt(i))) {
            i++;
        }
        int start = i;
        if (i < text.length() && (text.charAt(i) == '-' || text.charAt(i) == '+')) {
            i++;
        }
        while (i < text.length() && Character.isDigit(text.charAt(i))) {
            i++;
        }
        if (i == start || (i == start + 1 && !Character.isDigit(text.charAt(start)))) {
            return fallback;
        }
        try {
            return Integer.parseInt(text.substring(start, i));
        } catch (NumberFormatException e) {
            return fallback;
        }
    }

    public static String parseLineValue(String text, String prefix) {
        if (text == null) {
            return null;
        }
        int idx = text.indexOf(prefix);
        if (idx < 0) {
            return null;
        }
        int start = idx + prefix.length();
        int end = text.indexOf('\n', start);
        String raw = end < 0 ? text.substring(start) : text.substring(start, end);
        return raw.trim();
    }

    public static String extractRegexGroup(String text, String regex) {
        if (text == null) {
            return null;
        }
        java.util.regex.Matcher m = java.util.regex.Pattern.compile(regex).matcher(text);
        if (m.find() && m.groupCount() >= 1) {
            return m.group(1);
        }
        return null;
    }

    public String buildHealthJson(TelecomController telecom, TelephonyAudioEngine audio) {
        String oneUi = getSystemProperty("ro.build.version.oneui", "unknown");
        String serial = getSystemProperty("ro.serialno", "unknown");
        boolean hasAgmplay = new File("/vendor/bin/agmplay").exists();
        boolean hasAgmcap = new File("/vendor/bin/agmcap").exists();

        StringBuilder sb = new StringBuilder("{");
        sb.append("\"status\":\"ok\",");
        sb.append("\"device\":{");
        sb.append("\"manufacturer\":").append(JsonUtil.quote(Build.MANUFACTURER)).append(',');
        sb.append("\"model\":").append(JsonUtil.quote(Build.MODEL)).append(',');
        sb.append("\"serial\":").append(JsonUtil.quote(serial)).append(',');
        sb.append("\"sdk_int\":").append(Build.VERSION.SDK_INT).append(',');
        sb.append("\"release\":").append(JsonUtil.quote(Build.VERSION.RELEASE)).append(',');
        sb.append("\"oneui_version\":").append(JsonUtil.quote(oneUi));
        sb.append("},");
        sb.append("\"battery\":").append(getBatteryInfoJson()).append(',');
        sb.append("\"sim\":").append(getSimInfoJson()).append(',');
        sb.append("\"telephony_audio_devices\":").append(getTelephonyDevicesJson()).append(',');
        sb.append("\"audio_engine\":").append(audio.getStatusJson()).append(',');
        sb.append("\"call\":").append(telecom.getCurrentStateJson()).append(',');
        sb.append("\"capabilities\":{");
        sb.append("\"agmplay_present\":").append(hasAgmplay).append(',');
        sb.append("\"agmcap_present\":").append(hasAgmcap).append(',');
        sb.append("\"incall_music_stereo_only\":true,");
        sb.append("\"frame_sample_rate\":16000,");
        sb.append("\"frame_bytes_mono\":640");
        sb.append("}");
        sb.append('}');
        return sb.toString();
    }
}
