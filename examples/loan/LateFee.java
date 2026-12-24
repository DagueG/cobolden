import java.io.*;
import java.math.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;

/**
 * LATEFEE in Java, with three mistakes. Two were put in on purpose: money is rounded
 * the way Java likes it, and one limit of the fee table is off by a day. The third
 * was ours, and the tests found it: a balance that outgrows its COBOL field is cut
 * at each payment there, and only when the file is written here.
 */
public class LateFee {
    record Loan(byte kind, BigDecimal balance, BigDecimal fees, int late) {}

    static final BigDecimal FIVE = new BigDecimal("5.00");

    static BigDecimal unpack(byte[] b, int at, int size) {
        StringBuilder digits = new StringBuilder();
        for (int i = at; i < at + size; i++) digits.append(String.format("%02x", b[i]));
        char sign = digits.charAt(digits.length() - 1);
        BigDecimal value = new BigDecimal(new BigInteger(digits.substring(0, digits.length() - 1)), 2);
        return sign == 'd' || sign == 'b' ? value.negate() : value;
    }

    static byte[] pack(BigDecimal value, int size) {
        BigInteger limit = BigInteger.TEN.pow(size * 2 - 1);
        String text = String.format("%0" + (size * 2 - 1) + "d", value.unscaledValue().abs().mod(limit)) + (value.signum() < 0 ? "d" : "c");
        return HexFormat.of().parseHex(text);
    }

    static String text(byte[] b, int at, int size) {
        return new String(b, at, size, StandardCharsets.ISO_8859_1);
    }

    static BigDecimal rate(int days, byte kind) {
        if (days <= 5 && kind == 'P') return new BigDecimal("0.0000");
        if (days < 30) return new BigDecimal("0.0125");
        if (days <= 90) return new BigDecimal("0.0350");
        return new BigDecimal("0.0800");
    }

    static BigDecimal fee(BigDecimal amount, int days, byte kind, char channel) {
        if (days == 0) return new BigDecimal("0.00");
        BigDecimal rate = rate(days, kind);
        BigDecimal fee = amount.multiply(rate).setScale(2, RoundingMode.HALF_EVEN).remainder(new BigDecimal("100000"));
        if (fee.compareTo(FIVE) < 0 && rate.signum() > 0) fee = FIVE;
        if (channel == 'B') fee = fee.add(new BigDecimal("1.50"));
        return fee.remainder(new BigDecimal("100000"));
    }

    static void notice(OutputStream out, String id, String text, BigDecimal fee) throws IOException {
        out.write(String.format(Locale.US, "%s%-24s%,9.2f ", id, text, fee).getBytes(StandardCharsets.ISO_8859_1));
    }

    public static void main(String[] args) throws IOException {
        Path payments = Path.of("PAYMENTS"), loans = Path.of("LOANS");
        if (!Files.exists(payments) || !Files.exists(loans)) {
            System.out.println("CANNOT OPEN " + (Files.exists(payments) ? "00" : "35") + " " + (Files.exists(loans) ? "00" : "35"));
            System.exit(12);
        }
        byte[] data = Files.readAllBytes(loans), rows = Files.readAllBytes(payments);
        Map<String, Loan> book = new TreeMap<>();
        for (int k = 0; k < data.length; k += 19)
            book.put(text(data, k, 6), new Loan(data[k + 6], unpack(data, k + 7, 6), unpack(data, k + 13, 4), Integer.parseInt(text(data, k + 17, 2))));
        int read = 0, refused = 0;
        try (OutputStream notices = new BufferedOutputStream(Files.newOutputStream(Path.of("NOTICES")))) {
            for (int k = 0; k < rows.length; k += 15) {
                read++;
                String id = text(rows, k, 6);
                BigDecimal amount = unpack(rows, k + 6, 5);
                Loan loan = book.get(id);
                if (loan == null || amount.signum() <= 0) {
                    refused++;
                    notice(notices, id, loan == null ? "UNKNOWN LOAN" : "AMOUNT IS NOT POSITIVE", new BigDecimal("0.00"));
                    continue;
                }
                BigDecimal fee = fee(amount, Integer.parseInt(text(rows, k + 11, 3)), loan.kind(), (char) rows[k + 14]);
                int late = loan.late();
                if (fee.signum() > 0) {
                    late = Math.min(late + 1, 99);
                    notice(notices, id, "LATE FEE CHARGED", fee);
                }
                book.put(id, new Loan(loan.kind(), loan.balance().subtract(amount).add(fee), loan.fees().add(fee), late));
            }
        }
        try (OutputStream out = new BufferedOutputStream(Files.newOutputStream(loans))) {
            for (Map.Entry<String, Loan> e : book.entrySet()) {
                Loan l = e.getValue();
                out.write(e.getKey().getBytes(StandardCharsets.ISO_8859_1));
                out.write(l.kind());
                out.write(pack(l.balance(), 6));
                out.write(pack(l.fees(), 4));
                out.write(String.format("%02d", l.late()).getBytes(StandardCharsets.ISO_8859_1));
            }
        }
        System.out.printf("READ    %05d%nREFUSED %05d%n", read, refused);
        System.exit(refused > 0 ? 4 : 0);
    }
}
