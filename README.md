# cobolden

Regression tests for COBOL programs, written by the machine.

Give it a COBOL source. It searches for inputs that take every branch, runs them under
GnuCOBOL and records what the program does. From then on you can change the program, or
rewrite it in another language, and see which of the recorded results no longer hold.

No mainframe, no test data and no knowledge of the program are needed.

```console
$ cobolden generate examples/loan/LATEFEE.cbl
LATEFEE: 25 tests
  lines     57/57  (100.0 %, from GnuCOBOL's trace)
  branches  26/26  (100.0 %)
  mistakes  105/118 small changes to the program make a test fail  (89 %)
  written to LATEFEE.tests.json and LATEFEE.tests.html
```

The page it writes is the listing of the program. Pick a line to see which tests reach it, or
a test to see its inputs, its results and the lines it runs.

![The report: a listing on the left, one test on the right](docs/report.png)

The page itself is in [docs/sample](docs/sample/CBTRN02C.tests.html).

## Checking a rewrite

`examples/loan` holds the same small program in COBOL, Python and Java. The Java one is wrong
in three places. We put two of them there. The third was ours, and the tests found it.

```console
$ cobolden verify LATEFEE.tests.json java LateFee.java
case-015 differs (line 98: PM-DAYS-LATE equal to 0)
    LOANS record 3, LN-BALANCE: expected X'00000000000C', got X'00000000000D'
case-016 differs (line 98: PM-DAYS-LATE just above 0)
    LOANS record 3, LN-BALANCE: expected 5.00, got -999999995.00
case-017 differs (line 118: WS-FEE >= 5)
    LOANS record 1, LN-BALANCE: expected -98750.97, got -98750.98
    LOANS record 1, LN-FEES: expected 1251.03, got 1251.02
    NOTICES record 1, NT-FEE: expected ' 1,250.03', got ' 1,250.02'
case-022 differs (line 107: PM-DAYS-LATE equal to 30, other PM-AMOUNT)
    LOANS record 2, LN-BALANCE: expected -7679.55, got -7504.55
    LOANS record 2, LN-FEES: expected 98.22, got 273.22
    NOTICES record 1, NT-FEE: expected '    97.22', got '   272.22'
20 of 24 tests give the COBOL result; 1 need a system failure and were skipped
```

- `case-022`: `days < 30` where the COBOL says `<= 30`.
- `case-017`: `HALF_EVEN` rounds 2.5 to 2, COBOL's `ROUNDED` gives 3.
- `case-016`: a COBOL field drops the digits that do not fit after every statement.
  `BigDecimal` keeps them until the record is written. `case-015` is the same mistake: the sign of
  a zero gives it away.

These are the usual ways a rewrite goes wrong, so cobolden looks for them on purpose. It puts
small mistakes into the program one at a time: a limit off by one, a rounding left out, a
result cut too late, a statement missing. When no test notices, it searches for one that does.

The rewrite can be in any language. It runs as a command in a folder that holds the input
files as plain fixed-length records, and its files, output and exit code are compared field by
field with the originals. [docs/translation.md](docs/translation.md) has the details.

## Install

You need Python 3.11, GnuCOBOL 3 and a C compiler.

```console
$ sudo apt install gnucobol3 gcc
$ pip install git+https://github.com/DagueG/cobolden
```

## Commands

| | |
|---|---|
| `cobolden generate PROG.cbl -I copybooks` | find tests and record the results |
| `cobolden check PROG.cbl PROG.tests.json -I copybooks` | replay them on a changed program |
| `cobolden verify PROG.tests.json COMMAND` | replay them on a rewrite |
| `cobolden mcp` | offer all this to a coding agent, over the Model Context Protocol |

The suite is a JSON file made to be committed. The same program always gives the same suite,
unless the search runs out of time.

In GitHub Actions:

```yaml
- uses: DagueG/cobolden@main
  with:
    program: src/LATEFEE.cbl
    suite: tests/LATEFEE.tests.json
    copy: src/copybooks
```

For Claude Code: `claude mcp add cobolden -- cobolden mcp`.

## How far it goes

Measured on [AWS CardDemo](https://github.com/aws-samples/aws-mainframe-modernization-carddemo), a
credit card system that Amazon wrote to look like the real thing: 44 programs, with files, CICS,
DB2 and IMS. Two minutes of search for each program, without any help or setting:

| | Programs | Statement lines run | Branches taken | Small mistakes noticed |
|---|---|---|---|---|
| Batch | 16 | 99.5 % (2,046 of 2,057) | 97.5 % (656 of 673) | 80 % (2,198 of 2,760) |
| Online | 22 | 90.4 % (5,879 of 6,503) | 85.8 % (2,179 of 2,540) | 85 % (6,079 of 7,179) |

- Lines come from GnuCOBOL's trace, over the tests that both sides agree on: 1,033 of 1,036.
- Large screens are the weak point. `COACTUPC`, 4,000 lines and some thirty checked fields, stays at
  75 % of its lines. A longer search helps.
- The other 6 programs do not run: 3 need IBM's MQ copybooks, which CardDemo does not include, 2 are
  refused by GnuCOBOL and 1 walks through z/OS control blocks.
- Mistakes are counted in code that the tests reach. For `COACTUPC` they are a random sample of 246
  out of 1,615. Many that go unnoticed change nothing you could see, such as a value that is
  overwritten before anyone reads it.
- It found a real defect along the way: `COMEN01C` reads entry 0 of a table that starts at 1 when
  the option is left empty (line 136).

The interpreter was checked against the NIST COBOL-85 suite. Of its individual tests, 8,276 pass and
343 fail. Under the GnuCOBOL 3.1.2 of Ubuntu, which cannot compile some of the programs, 8,152 pass
and 319 fail. Of the 390 main programs, 349 end with the same totals on both sides.

`bench/` has the scripts that produce these numbers.

## What it understands

- COBOL-85 with the usual IBM additions, fixed or free format, `COPY REPLACING`.
- Sequential, line sequential, relative and indexed files, `SORT` and `MERGE`. A file can be
  missing, empty, or fail at any operation.
- `EXEC CICS` (maps, files, `COMMAREA`, `HANDLE`, `LINK`, `XCTL`), `EXEC SQL` and `EXEC DLI`.
  Nothing has to be running: what the screen, the database or the called program answers is an
  input of the test.
- Programs called with `CALL`. If their source is not there, what they return is an input too.

It refuses Report Writer, the Communication Section and `SET ADDRESS OF` a pointer, and says so.

## What it does not tell you

**A green check does not prove that a change is harmless.** `check` replays the recorded inputs. It
notices when an existing limit moves, but a rule you add, such as "nothing to pay after 365 days",
passes when no recorded input meets it. Run `generate` again on the new version and compare.

**The tests record what the program does, not what it should do.** If the program has a bug,
the bug is in the expected results. That is what you want before a change or a rewrite, and it
does not replace someone who knows the business.

**GnuCOBOL is not Enterprise COBOL.** Results come from GnuCOBOL in its IBM mode, in ASCII. The
order of letters and digits differs from EBCDIC, and so may anything the standard leaves
open. When a field that should hold a number holds something else, compilers part ways. Runs that
calculate with such a field are left out. Lines that only compare or copy one are listed.

**Some inputs cannot happen in production.** Each screen and each answer is chosen freely, so a
test may show a state no user can reach.

**Missing branches may be dead code or just hard to reach.** cobolden cannot tell which.

## How it works

The program runs in an interpreter that keeps, next to every byte, the formula that says how
it depends on the inputs. Each decision on the way gives an equation. Turning one round and
asking the [Z3](https://github.com/Z3Prover/z3) solver gives the input that goes the other way.
This is known as concolic execution.

Work happens on bytes because COBOL does: `REDEFINES`, packed decimals and group moves mean that
one field is often another one in disguise.

GnuCOBOL then runs every test. It has the last word: a test on which our interpreter and
GnuCOBOL disagree is dropped and reported, never published.

## Related work

- [Zeus](https://github.com/ykwyuta/Zeus) runs z/OS applications on Linux and Windows, and its
  `ztestgen` also generates tests by concolic execution. It covers far more of the mainframe than
  this project does. It records the results of its own runtime, and its goal is branch coverage.
- IBM researchers described the idea for watsonx Code Assistant for Z in
  [Automated Testing of COBOL to Java Transformation](https://arxiv.org/abs/2504.10548).
- [RebirthProof](https://github.com/Rishith-17/RebirthProof),
  [cobol-bridge](https://github.com/clarkejayden/cobol-bridge) and
  [Proof-Carrying Modernization](https://github.com/tejasvi/proof-carrying-modernization) start from the
  translation: they produce one, then test or prove it. This project does not translate. It works on
  the COBOL as it is, CICS and SQL included, and checks a rewrite whoever wrote it.
- [COBOL Check](https://github.com/openmainframeproject/cobol-check) and
  [Cobalto](https://github.com/abstracta/cobalto) run the tests that you write.

## License

Apache 2.0. The numbers above come from [AWS CardDemo](https://github.com/aws-samples/aws-mainframe-modernization-carddemo)
(Apache 2.0) and from the NIST COBOL-85 suite. Neither is included here, apart from one CardDemo
program shown in the sample report.
