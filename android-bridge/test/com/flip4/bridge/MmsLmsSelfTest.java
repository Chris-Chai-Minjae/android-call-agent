package com.flip4.bridge;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;

/**
 * Pure JVM self-tests for MmsPduBuilder OMA 1.2 M-Send.req encoding and SmsController SMS/LMS routing.
 */
public final class MmsLmsSelfTest {

    private static final class FixedPartsDivider implements SmsController.MessageDivider {
        private final int partCount;

        FixedPartsDivider(int partCount) {
            this.partCount = partCount;
        }

        @Override
        public ArrayList<String> divide(String text) {
            ArrayList<String> parts = new ArrayList<>();
            for (int i = 0; i < partCount; i++) {
                parts.add(text);
            }
            return parts;
        }
    }

    private MmsLmsSelfTest() {}

    public static void main(String[] args) {
        testNormalizeRecipientPlmn();
        testBuildSendReqPduShortAndLongKorean();
        testInvalidPduInputsThrow();
        testSmsVsLmsRoutingBoundaries();
        testSendSuccessJsonFormat();
        System.out.println("MmsLmsSelfTest: ALL PASSED");
    }

    private static void testNormalizeRecipientPlmn() {
        assertEquals("01012345678/TYPE=PLMN", MmsPduBuilder.normalizeRecipientPlmn("010-1234-5678"), "dashed local");
        assertEquals("01012345678/TYPE=PLMN", MmsPduBuilder.normalizeRecipientPlmn("+82 10-1234-5678"), "+82 prefix");
        assertEquals("01012345678/TYPE=PLMN", MmsPduBuilder.normalizeRecipientPlmn("+82 010-1234-5678"), "+820 prefix");

        assertThrowsIAE("", "empty phone");
        assertThrowsIAE("   ", "blank phone");
        assertThrowsIAE("+82 ---", "no digits after +82");
    }

    private static void testBuildSendReqPduShortAndLongKorean() {
        String shortBody = "안녕하세요. 상담 관련 안내드립니다.\n온라인 예약: https://example.com/booking";
        verifyDecodedSendReq(
                MmsPduBuilder.buildSendReqPdu("+82 10-1234-5678", shortBody, "tx-short-1"),
                "tx-short-1",
                "01012345678/TYPE=PLMN",
                shortBody);

        StringBuilder longSb = new StringBuilder();
        for (int i = 0; i < 60; i++) {
            longSb.append("가나다라마바사");
        }
        String longBody = longSb.toString();
        assertTrue(longBody.getBytes(StandardCharsets.UTF_8).length > 127, "long body should require multi-byte uintvar");
        verifyDecodedSendReq(
                MmsPduBuilder.buildSendReqPdu("010-1234-5678", longBody, "tx-long-2"),
                "tx-long-2",
                "01012345678/TYPE=PLMN",
                longBody);
    }

    private static void testInvalidPduInputsThrow() {
        boolean threwText = false;
        try {
            MmsPduBuilder.buildSendReqPdu("01012345678", "   ");
        } catch (IllegalArgumentException expected) {
            threwText = true;
        }
        assertTrue(threwText, "blank text should throw IllegalArgumentException");

        boolean threwTx = false;
        try {
            MmsPduBuilder.buildSendReqPdu("01012345678", "본문", "bad\u0080tx");
        } catch (IllegalArgumentException expected) {
            threwTx = true;
        }
        assertTrue(threwTx, "non-ASCII transactionId should throw IllegalArgumentException");
    }

    private static void testSmsVsLmsRoutingBoundaries() {
        SmsController.MessageDivider singlePartDivider = new FixedPartsDivider(1);
        SmsController.MessageDivider twoPartDivider = new FixedPartsDivider(2);

        String korean80Bytes = repeatChar('가', 40);
        assertEquals(80, SmsController.koreanByteLength(korean80Bytes), "40 Korean chars = 80 EUC-KR bytes");
        assertEquals(
                SmsController.TRANSPORT_SMS,
                SmsController.classifyOutboundTransport(singlePartDivider, korean80Bytes),
                "80B Korean fits SMS");

        String korean82Bytes = repeatChar('가', 41);
        assertEquals(82, SmsController.koreanByteLength(korean82Bytes), "41 Korean chars = 82 EUC-KR bytes");
        assertEquals(
                SmsController.TRANSPORT_LMS,
                SmsController.classifyOutboundTransport(singlePartDivider, korean82Bytes),
                "82B Korean must route to LMS");

        String regression125 = "안녕하세요, 샘플 상담센터 AI 상담 도우미입니다. 어떤 도움이 필요하신지 편하게 말씀해 주세요.\n온라인 예약: https://example.com/booking";
        assertTrue(SmsController.koreanByteLength(regression125) > 80, "regression sample > 80B");
        assertEquals(
                SmsController.TRANSPORT_LMS,
                SmsController.classifyOutboundTransport(singlePartDivider, regression125),
                "regression reply must route to single LMS");

        String ascii68 = repeatChar('a', 68);
        String ascii69 = repeatChar('a', 69);
        assertEquals(
                SmsController.TRANSPORT_SMS,
                SmsController.classifyOutboundTransport(singlePartDivider, ascii68),
                "68 ASCII chars fit SMS");
        assertEquals(
                SmsController.TRANSPORT_LMS,
                SmsController.classifyOutboundTransport(singlePartDivider, ascii69),
                "69 ASCII chars (>68) route to LMS");

        assertEquals(
                SmsController.TRANSPORT_LMS,
                SmsController.classifyOutboundTransport(twoPartDivider, "짧은문자"),
                "divideMessage > 1 part must route to LMS");

        String korean2000Bytes = repeatChar('가', 1000);
        String korean2002Bytes = repeatChar('가', 1001);
        assertEquals(
                SmsController.TRANSPORT_LMS,
                SmsController.classifyOutboundTransport(singlePartDivider, korean2000Bytes),
                "2000B Korean fits LMS");
        assertEquals(
                SmsController.ROUTE_TOO_LONG,
                SmsController.classifyOutboundTransport(singlePartDivider, korean2002Bytes),
                "2002B Korean exceeds LMS limit");

        assertEquals(
                SmsController.ROUTE_EMPTY,
                SmsController.classifyOutboundTransport(singlePartDivider, " \r\n\t "),
                "whitespace text routes to empty");
    }

    private static void testSendSuccessJsonFormat() {
        String smsJson = SmsController.buildSendSuccessJson(
                1, SmsController.TRANSPORT_SMS, "01012345678", "single_part:SmsManager.sendTextMessage");
        assertTrue(smsJson.contains("\"ok\":true"), "sms ok");
        assertTrue(smsJson.contains("\"parts\":1"), "sms parts=1");
        assertTrue(smsJson.contains("\"transport\":\"sms\""), "sms transport");
        assertTrue(smsJson.contains("\"method\":\"single_part:SmsManager.sendTextMessage\""), "sms method");

        String lmsJson = SmsController.buildSendSuccessJson(
                1, SmsController.TRANSPORT_LMS, "01012345678", "lms:IMms.sendMessage");
        assertTrue(lmsJson.contains("\"ok\":true"), "lms ok");
        assertTrue(lmsJson.contains("\"parts\":1"), "lms parts=1");
        assertTrue(lmsJson.contains("\"transport\":\"lms\""), "lms transport");
        assertTrue(lmsJson.contains("\"method\":\"lms:IMms.sendMessage\""), "lms method");
    }

    private static void verifyDecodedSendReq(
            byte[] pdu,
            String expectedTxId,
            String expectedToPlmn,
            String expectedText) {
        int[] pos = new int[] { 0 };

        // X-Mms-Message-Type: m-send-req
        assertByte(0x8C, pdu[pos[0]++], "Message-Type tag");
        assertByte(0x80, pdu[pos[0]++], "m-send-req");

        // X-Mms-Transaction-Id
        assertByte(0x98, pdu[pos[0]++], "Transaction-Id tag");
        assertEquals(expectedTxId, readCString(pdu, pos), "Transaction-Id value");

        // X-Mms-MMS-Version: 1.2
        assertByte(0x8D, pdu[pos[0]++], "MMS-Version tag");
        assertByte(0x92, pdu[pos[0]++], "MMS-Version 1.2");

        // From: insert-address-token
        assertByte(0x89, pdu[pos[0]++], "From tag");
        assertByte(0x01, pdu[pos[0]++], "From length");
        assertByte(0x81, pdu[pos[0]++], "insert-address-token");

        // To
        assertByte(0x97, pdu[pos[0]++], "To tag");
        assertEquals(expectedToPlmn, readCString(pdu, pos), "To value");

        // X-Mms-Message-Class: Personal
        assertByte(0x8A, pdu[pos[0]++], "Message-Class tag");
        assertByte(0x80, pdu[pos[0]++], "Personal");

        // X-Mms-Delivery-Report: No
        assertByte(0x86, pdu[pos[0]++], "Delivery-Report tag");
        assertByte(0x81, pdu[pos[0]++], "Delivery-Report No");

        // X-Mms-Read-Report: No
        assertByte(0x90, pdu[pos[0]++], "Read-Report tag");
        assertByte(0x81, pdu[pos[0]++], "Read-Report No");

        // Content-Type: application/vnd.wap.multipart.mixed
        assertByte(0x84, pdu[pos[0]++], "Content-Type tag");
        assertByte(0xA3, pdu[pos[0]++], "multipart.mixed");

        // Body: 1 entry
        int nEntries = readUintvar(pdu, pos);
        assertEquals(1, nEntries, "nEntries");
        int partHeaderLen = readUintvar(pdu, pos);
        int partDataLen = readUintvar(pdu, pos);

        int headerStart = pos[0];
        int ctLen = readValueLength(pdu, pos);
        int ctStart = pos[0];
        assertByte(0x83, pdu[pos[0]++], "part text/plain");
        assertByte(0x81, pdu[pos[0]++], "param Charset");
        assertByte(0xEA, pdu[pos[0]++], "UTF-8 MIBenum 106 | 0x80");
        assertByte(0x85, pdu[pos[0]++], "param Name");
        assertEquals("text_0.txt", readCString(pdu, pos), "part Name");
        assertEquals(ctLen, pos[0] - ctStart, "part Content-Type value length");

        assertByte(0xC0, pdu[pos[0]++], "part Content-ID tag");
        assertByte(0x22, pdu[pos[0]++], "Content-ID quoted flag");
        assertEquals("<text_0.txt>", readCString(pdu, pos), "part Content-ID");

        assertByte(0x8E, pdu[pos[0]++], "part Content-Location tag");
        assertEquals("text_0.txt", readCString(pdu, pos), "part Content-Location");
        assertEquals(partHeaderLen, pos[0] - headerStart, "part header length");

        byte[] expectedUtf8 = expectedText.getBytes(StandardCharsets.UTF_8);
        assertEquals(expectedUtf8.length, partDataLen, "part data length");
        assertEquals(pdu.length, pos[0] + partDataLen, "exact PDU length");
        byte[] actualData = Arrays.copyOfRange(pdu, pos[0], pos[0] + partDataLen);
        assertEquals(expectedText, new String(actualData, StandardCharsets.UTF_8), "UTF-8 payload round-trip");
    }

    private static String readCString(byte[] pdu, int[] pos) {
        int start = pos[0];
        while (pos[0] < pdu.length && pdu[pos[0]] != 0) {
            pos[0]++;
        }
        assertTrue(pos[0] < pdu.length, "unterminated C string");
        String s = new String(pdu, start, pos[0] - start, StandardCharsets.US_ASCII);
        pos[0]++;
        return s;
    }

    private static int readUintvar(byte[] pdu, int[] pos) {
        int value = 0;
        int b;
        do {
            b = pdu[pos[0]++] & 0xFF;
            value = (value << 7) | (b & 0x7F);
        } while ((b & 0x80) != 0);
        return value;
    }

    private static int readValueLength(byte[] pdu, int[] pos) {
        int first = pdu[pos[0]++] & 0xFF;
        if (first < 31) {
            return first;
        }
        assertEquals(31, first, "expected length quote 0x1F");
        return readUintvar(pdu, pos);
    }

    private static String repeatChar(char c, int count) {
        StringBuilder sb = new StringBuilder(count);
        for (int i = 0; i < count; i++) {
            sb.append(c);
        }
        return sb.toString();
    }

    private static void assertThrowsIAE(String input, String label) {
        boolean threw = false;
        try {
            MmsPduBuilder.normalizeRecipientPlmn(input);
        } catch (IllegalArgumentException expected) {
            threw = true;
        }
        assertTrue(threw, label + " should throw IllegalArgumentException");
    }

    private static void assertByte(int expected, byte actual, String msg) {
        if ((actual & 0xFF) != expected) {
            throw new AssertionError(
                    msg + ": expected 0x" + Integer.toHexString(expected)
                            + " got 0x" + Integer.toHexString(actual & 0xFF));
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
