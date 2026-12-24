# Running a rewrite on the tests

`cobolden verify SUITE COMMAND` runs `COMMAND` once for each test, in an empty folder.

**Input files** are there under the name the COBOL program assigns (`SELECT LOANS ASSIGN TO LOANS`
gives a file called `LOANS`). A file that does not exist in the test is not there.

| COBOL file | What the rewrite finds |
|---|---|
| sequential, fixed length | records one after the other, without separator |
| sequential, variable length | each record after its length on 2 bytes (big endian) and 2 zero bytes |
| line sequential | lines ended by a newline, trailing spaces removed |
| indexed, relative | records one after the other, in key order |

Records are the bytes of the COBOL record, in ASCII. A packed field is a packed field.

**Output files** are read back from the same folder in the same formats and compared field by
field. Indexed and relative files must be in key order.

A zero with a minus sign (`X'...0D'` in a packed field) differs from a plain zero. COBOL really
writes both, and the comparison says so. Decide whether it matters to whoever reads the file.

**The rest**

- `ACCEPT` lines come on standard input. What `DISPLAY` prints is compared with standard output;
  trailing spaces do not matter.
- `RETURN-CODE` is the exit code. Where the COBOL program abends, any exit code but 0 will do.
- `COBOLDEN_NOW` holds the date and time the COBOL program saw, such as `2026-12-24T10:30:15`.
- `COBOLDEN_ARG1`, `COBOLDEN_ARG2`... hold the `USING` parameters in hexadecimal.

Tests that make a file operation fail, and tests of programs with `EXEC` statements or with
missing subprograms, are skipped: there is no common way to make a rewrite suffer the same.
The last line says how many.
