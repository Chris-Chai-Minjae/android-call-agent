package com.flip4.bridge;

import java.util.List;
import java.util.Locale;
import java.util.Map;

public final class JsonUtil {

    private JsonUtil() {}

    public static String escape(String value) {
        if (value == null) {
            return "";
        }
        StringBuilder sb = new StringBuilder(value.length() + 16);
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '"':
                    sb.append("\\\"");
                    break;
                case '\\':
                    sb.append("\\\\");
                    break;
                case '\b':
                    sb.append("\\b");
                    break;
                case '\f':
                    sb.append("\\f");
                    break;
                case '\n':
                    sb.append("\\n");
                    break;
                case '\r':
                    sb.append("\\r");
                    break;
                case '\t':
                    sb.append("\\t");
                    break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        return sb.toString();
    }

    public static String quote(String value) {
        if (value == null) {
            return "null";
        }
        return "\"" + escape(value) + "\"";
    }

    public static String intArray(int[] values) {
        if (values == null) {
            return "[]";
        }
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.length; i++) {
            if (i > 0) {
                sb.append(',');
            }
            sb.append(values[i]);
        }
        sb.append(']');
        return sb.toString();
    }

    public static String stringArray(List<String> values) {
        if (values == null) {
            return "[]";
        }
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.size(); i++) {
            if (i > 0) {
                sb.append(',');
            }
            sb.append(quote(values.get(i)));
        }
        sb.append(']');
        return sb.toString();
    }

    public static String rawObject(Map<String, String> entries) {
        StringBuilder sb = new StringBuilder("{");
        boolean first = true;
        for (Map.Entry<String, String> entry : entries.entrySet()) {
            if (!first) {
                sb.append(',');
            }
            first = false;
            sb.append(quote(entry.getKey())).append(':').append(entry.getValue());
        }
        sb.append('}');
        return sb.toString();
    }

    public static String extractString(String json, String key) {
        if (json == null || key == null) {
            return null;
        }
        int idx = findKeyValueStart(json, key);
        if (idx < 0 || idx >= json.length()) {
            return null;
        }
        if (json.charAt(idx) != '"') {
            return null;
        }
        StringBuilder sb = new StringBuilder();
        for (int i = idx + 1; i < json.length(); i++) {
            char c = json.charAt(i);
            if (c == '\\' && i + 1 < json.length()) {
                char next = json.charAt(++i);
                switch (next) {
                    case '"':
                    case '\\':
                    case '/':
                        sb.append(next);
                        break;
                    case 'b':
                        sb.append('\b');
                        break;
                    case 'f':
                        sb.append('\f');
                        break;
                    case 'n':
                        sb.append('\n');
                        break;
                    case 'r':
                        sb.append('\r');
                        break;
                    case 't':
                        sb.append('\t');
                        break;
                    case 'u':
                        if (i + 4 < json.length()) {
                            String hex = json.substring(i + 1, i + 5);
                            try {
                                sb.append((char) Integer.parseInt(hex, 16));
                                i += 4;
                            } catch (NumberFormatException ignored) {
                                sb.append("\\u").append(hex);
                                i += 4;
                            }
                        }
                        break;
                    default:
                        sb.append(next);
                        break;
                }
            } else if (c == '"') {
                return sb.toString();
            } else {
                sb.append(c);
            }
        }
        return null;
    }

    public static Boolean extractBoolean(String json, String key) {
        if (json == null || key == null) {
            return null;
        }
        int idx = findKeyValueStart(json, key);
        if (idx < 0) {
            return null;
        }
        if (json.regionMatches(idx, "true", 0, 4)) {
            return Boolean.TRUE;
        }
        if (json.regionMatches(idx, "false", 0, 5)) {
            return Boolean.FALSE;
        }
        return null;
    }

    public static boolean hasKey(String json, String key) {
        if (json == null || key == null) {
            return false;
        }
        return findKeyValueStart(json, key) >= 0;
    }

    public static String extractRawToken(String json, String key) {
        if (json == null || key == null) {
            return null;
        }
        int idx = findKeyValueStart(json, key);
        if (idx < 0 || idx >= json.length()) {
            return null;
        }
        char first = json.charAt(idx);
        if (first == '"' || first == '{' || first == '[') {
            return null;
        }
        int end = idx;
        while (end < json.length()) {
            char c = json.charAt(end);
            if (Character.isWhitespace(c) || c == ',' || c == '}' || c == ']') {
                break;
            }
            end++;
        }
        if (end == idx) {
            return null;
        }
        return json.substring(idx, end);
    }

    public static Integer extractInt(String json, String key) {
        String token = extractRawToken(json, key);
        if (token == null) {
            return null;
        }
        try {
            return Integer.parseInt(token);
        } catch (NumberFormatException ignored) {
            return null;
        }
    }

    public static Integer extractIntFlexible(String json, String key) {
        Integer raw = extractInt(json, key);
        if (raw != null) {
            return raw;
        }
        String str = extractString(json, key);
        if (str == null) {
            return null;
        }
        try {
            return Integer.parseInt(str.trim());
        } catch (NumberFormatException ignored) {
            return null;
        }
    }

    public static Double extractDouble(String json, String key) {
        String token = extractRawToken(json, key);
        if (token == null) {
            return null;
        }
        try {
            double val = Double.parseDouble(token);
            if (Double.isNaN(val) || Double.isInfinite(val)) {
                return null;
            }
            return val;
        } catch (NumberFormatException ignored) {
            return null;
        }
    }

    public static String formatDouble(double value) {
        return formatDouble(value, 6);
    }

    public static String formatDouble(double value, int decimals) {
        if (!Double.isFinite(value)) {
            return "0.0";
        }
        return String.format(Locale.US, "%." + decimals + "f", value);
    }

    private static int findKeyValueStart(String json, String key) {
        String pattern = "\"" + key + "\"";
        int from = 0;
        while (true) {
            int pos = json.indexOf(pattern, from);
            if (pos < 0) {
                return -1;
            }
            int i = pos + pattern.length();
            while (i < json.length() && Character.isWhitespace(json.charAt(i))) {
                i++;
            }
            if (i < json.length() && json.charAt(i) == ':') {
                i++;
                while (i < json.length() && Character.isWhitespace(json.charAt(i))) {
                    i++;
                }
                return i;
            }
            from = pos + pattern.length();
        }
    }
}
