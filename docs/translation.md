# Running a rewrite on the tests

`cobolden verify SUITE COMMAND` runs `COMMAND` once for each test, in an empty folder.
Everything after the suite belongs to the command: `cobolden verify LOAN.tests.json java -cp classes Loan`.
Paths that exist, class paths included, may be relative to where you are.

**Input files** are there under the name the COBOL program assigns (`SELECT LOANS ASSIGN TO LOANS`
gives a file called `LOANS`). A file that does not exist in the test is not there.

| COBOL file | What the rewrite finds |
|---|---|
| sequential, fixed length | records one after the other, without separator |
| sequential, variable length | each record after its length on 2 bytes (big endian) and 2 zero bytes |
| printed with `ADVANCING` | text: lines ended by a newline, a form feed before each new page |
| line sequential | lines ended by a newline, trailing spaces removed |
| indexed, relative | records one after the other, in key order |

Records are the bytes of the COBOL record, in ASCII. Packed fields (`COMP-3`) hold two digits in each
byte and end with the sign: `C` for plus, `D` for minus, `F` for a field without `S`. Binary fields
(`COMP`) are big endian.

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

**Reading the result**

`case-015 differs (made for line 118: WS-FEE >= 5)` says why the test exists: its input was chosen to
reach that line. The difference itself can come from anywhere. The fields listed below it are the
place to start.

When every test passes, `verify` lists what the tests say nothing about: branches never taken, table
entries never used, small mistakes in the COBOL program that no test would notice. The report that
`generate` wrote shows them on the listing.

## Java made by Hagane COBOL

`cobolden verify SUITE --cobj PROGRAM.cbl -I copybooks` translates the program itself, so there is no
command to write. Install Hagane COBOL 3.1.0 or later, and put its `cobj` on the `PATH`. If its
`libcobj.jar` is not in `lib/hagane-cobol` next to it, add the file to `CLASSPATH`. `-L` gives the folder
of the programs it calls.

opensource COBOL 4J works in the same way, with its library in `lib/opensourcecobol4j`. Its command is
named `cobj` too: the first one on the `PATH` is used. The README lists the problems it has for now.

- The translation uses `-std=ibm`, or the default settings for a suite made with `--dialect gnu`.
- Indexed and relative files have a format of their own there. They are filled before each test and
  read back after it by small COBOL programs, translated in the same way.
- The clock stands at the date and time of the test (on Linux).
- Parameters come from a small calling program. What the program leaves in them is not compared.
- A subprogram without source does nothing. `CEE3ABD` and `ILBOABN0`, which make a program abend, end it
  with `STOP RUN` and code 16.
- In sequential files of variable-length records, the length before each record has the form of GnuCOBOL.
  Hagane COBOL 3.1.0 is told so with `COB_VARSEQ_FORMAT=0`. Older versions and opensource COBOL 4J always
  use another form, so these files differ.
- `DISPLAY` writes signed and packed numbers differently from one compiler to another: `01234-`,
  `-012.34`. Lines that only differ in that way count as the same.

`bench/cobj/run.py` does this for the batch programs of CardDemo.
