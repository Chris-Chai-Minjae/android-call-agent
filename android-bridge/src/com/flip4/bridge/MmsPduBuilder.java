package com.flip4.bridge;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Pure Java OMA-TS-MMS-ENC v1.2 M-Send.req binary PDU encoder for UTF-8 text/plain LMS messages.
 */
public final class MmsPduBuilder {

    static final int MESSAGE_TYPE_FIELD = 0x8C;
    static final int MESSAGE_TYPE_SEND_REQ = 0x80;
    static final int TRANSACTION_ID_FIELD = 0x98;
    static final int MMS_VERSION_FIELD = 0x8D;
    static final int MMS_VERSION_1_2 = 0x92;
    static final int FROM_FIELD = 0x89;
    static final int FROM_INSERT_ADDRESS_TOKEN = 0x81;
    static final int TO_FIELD = 0x97;
    static final int MESSAGE_CLASS_FIELD = 0x8A;
    static final int MESSAGE_CLASS_PERSONAL = 0x80;
    static final int DELIVERY_REPORT_FIELD = 0x86;
    static final int DELIVERY_REPORT_NO = 0x81;
    static final int READ_REPORT_FIELD = 0x90;
    static final int READ_REPORT_NO = 0x81;
    static final int CONTENT_TYPE_FIELD = 0x84;

    static final int WELL_KNOWN_MULTIPART_MIXED = 0xA3;
    static final int WELL_KNOWN_TEXT_PLAIN = 0x83;
    static final int PARAM_CHARSET = 0x81;
    static final int CHARSET_UTF8_SHORT = 0xEA; // 106 | 0x80
    static final int PARAM_NAME = 0x85;
    static final int PART_HEADER_CONTENT_LOCATION = 0x8E;
    static final int PART_HEADER_CONTENT_ID = 0xC0;

    private static final int LENGTH_QUOTE = 0x1F;
    private static final int QUOTED_STRING_FLAG = 0x22;
    private static final String PART_FILENAME = "text_0.txt";
    private static final String PART_CONTENT_ID = "<text_0.txt>";
    private static final AtomicInteger TX_SEQ = new AtomicInteger(0);

    private MmsPduBuilder() {}

    public static byte[] buildSendReqPdu(String rawRecipient, String text) {
        String txId = "f4-" + System.currentTimeMillis() + "-" + TX_SEQ.incrementAndGet();
        return buildSendReqPdu(rawRecipient, text, txId);
    }

    public static byte[] buildSendReqPdu(String rawRecipient, String text, String transactionId) {
        if (text == null || text.trim().isEmpty()) {
            throw new IllegalArgumentException("text must not be empty");
        }
        String plmnRecipient = normalizeRecipientPlmn(rawRecipient);
        String txId = validateTransactionId(transactionId);

        byte[] txIdBytes = txId.getBytes(StandardCharsets.US_ASCII);
        byte[] toBytes = plmnRecipient.getBytes(StandardCharsets.US_ASCII);
        byte[] textUtf8Bytes = text.getBytes(StandardCharsets.UTF_8);

        ByteArrayOutputStream out = new ByteArrayOutputStream(128 + textUtf8Bytes.length);

        // X-Mms-Message-Type: m-send-req
        out.write(MESSAGE_TYPE_FIELD);
        out.write(MESSAGE_TYPE_SEND_REQ);

        // X-Mms-Transaction-Id
        out.write(TRANSACTION_ID_FIELD);
        writeTextString(out, txIdBytes);

        // X-Mms-MMS-Version: 1.2
        out.write(MMS_VERSION_FIELD);
        out.write(MMS_VERSION_1_2);

        // From: insert-address-token
        out.write(FROM_FIELD);
        out.write(0x01);
        out.write(FROM_INSERT_ADDRESS_TOKEN);

        // To: <digits>/TYPE=PLMN
        out.write(TO_FIELD);
        writeTextString(out, toBytes);

        // X-Mms-Message-Class: Personal
        out.write(MESSAGE_CLASS_FIELD);
        out.write(MESSAGE_CLASS_PERSONAL);

        // X-Mms-Delivery-Report: No
        out.write(DELIVERY_REPORT_FIELD);
        out.write(DELIVERY_REPORT_NO);

        // X-Mms-Read-Report: No
        out.write(READ_REPORT_FIELD);
        out.write(READ_REPORT_NO);

        // Content-Type: application/vnd.wap.multipart.mixed (must be the final PDU header)
        out.write(CONTENT_TYPE_FIELD);
        out.write(WELL_KNOWN_MULTIPART_MIXED);

        // Multipart body: 1 text/plain UTF-8 part
        out.write(0x01);

        byte[] partHeaders = buildTextPlainPartHeaders();
        writeUintvar(out, partHeaders.length);
        writeUintvar(out, textUtf8Bytes.length);
        out.write(partHeaders, 0, partHeaders.length);
        out.write(textUtf8Bytes, 0, textUtf8Bytes.length);

        return out.toByteArray();
    }

    public static String normalizeRecipientPlmn(String rawRecipient) {
        if (rawRecipient == null) {
            throw new IllegalArgumentException("recipient must not be null");
        }
        String trimmed = rawRecipient.trim();
        if (trimmed.isEmpty()) {
            throw new IllegalArgumentException("recipient must not be empty");
        }
        String digits;
        if (trimmed.startsWith("+82")) {
            String restDigits = extractAsciiDigits(trimmed.substring(3));
            if (restDigits.isEmpty()) {
                throw new IllegalArgumentException("recipient contains no digits");
            }
            digits = restDigits.startsWith("0") ? restDigits : ("0" + restDigits);
        } else {
            digits = extractAsciiDigits(trimmed);
            if (digits.isEmpty()) {
                throw new IllegalArgumentException("recipient contains no digits");
            }
        }
        return digits + "/TYPE=PLMN";
    }

    private static byte[] buildTextPlainPartHeaders() {
        byte[] filenameBytes = PART_FILENAME.getBytes(StandardCharsets.US_ASCII);
        byte[] contentIdBytes = PART_CONTENT_ID.getBytes(StandardCharsets.US_ASCII);

        ByteArrayOutputStream ctBuf = new ByteArrayOutputStream(32);
        ctBuf.write(WELL_KNOWN_TEXT_PLAIN);
        ctBuf.write(PARAM_CHARSET);
        ctBuf.write(CHARSET_UTF8_SHORT);
        ctBuf.write(PARAM_NAME);
        writeTextString(ctBuf, filenameBytes);
        byte[] ctBytes = ctBuf.toByteArray();

        ByteArrayOutputStream headers = new ByteArrayOutputStream(64);
        writeValueLength(headers, ctBytes.length);
        headers.write(ctBytes, 0, ctBytes.length);

        headers.write(PART_HEADER_CONTENT_ID);
        headers.write(QUOTED_STRING_FLAG);
        headers.write(contentIdBytes, 0, contentIdBytes.length);
        headers.write(0x00);

        headers.write(PART_HEADER_CONTENT_LOCATION);
        writeTextString(headers, filenameBytes);

        return headers.toByteArray();
    }

    static void writeUintvar(ByteArrayOutputStream out, int value) {
        if (value < 0) {
            throw new IllegalArgumentException("uintvar must be non-negative: " + value);
        }
        byte[] buf = new byte[5];
        int idx = 4;
        buf[idx] = (byte) (value & 0x7F);
        int v = value >>> 7;
        while (v > 0) {
            idx--;
            buf[idx] = (byte) ((v & 0x7F) | 0x80);
            v >>>= 7;
        }
        out.write(buf, idx, 5 - idx);
    }

    static void writeValueLength(ByteArrayOutputStream out, int value) {
        if (value < 0) {
            throw new IllegalArgumentException("value length must be non-negative: " + value);
        }
        if (value < LENGTH_QUOTE) {
            out.write(value);
        } else {
            out.write(LENGTH_QUOTE);
            writeUintvar(out, value);
        }
    }

    private static void writeTextString(ByteArrayOutputStream out, byte[] asciiBytes) {
        if (asciiBytes.length > 0 && (asciiBytes[0] & 0xFF) > 0x7F) {
            out.write(0x7F);
        }
        out.write(asciiBytes, 0, asciiBytes.length);
        out.write(0x00);
    }

    private static String extractAsciiDigits(String s) {
        StringBuilder sb = new StringBuilder(s.length());
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c >= '0' && c <= '9') {
                sb.append(c);
            }
        }
        return sb.toString();
    }

    private static String validateTransactionId(String raw) {
        if (raw == null) {
            throw new IllegalArgumentException("transactionId must not be null");
        }
        String trimmed = raw.trim();
        if (trimmed.isEmpty()) {
            throw new IllegalArgumentException("transactionId must not be empty");
        }
        for (int i = 0; i < trimmed.length(); i++) {
            char c = trimmed.charAt(i);
            if (c < 0x20 || c > 0x7E) {
                throw new IllegalArgumentException("transactionId must be printable US-ASCII");
            }
        }
        return trimmed;
    }
}
