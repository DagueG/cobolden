# cobolden

Tells you what a change to a COBOL program really changes, and whether a rewrite still does the
same thing. No mainframe, no test data and no knowledge of the program are needed.

**[See it on real programs](https://dagueg.github.io/cobolden/)**, nothing to install.

## What does this change change?

A maintainer adds three lines: nothing to pay after 365 days. The tests recorded before the
change all pass, because none of them has a payment that late.

`cobolden diff` takes both versions and searches for an input on which they part:

```console
$ cobolden diff examples/loan/LATEFEE.cbl examples/loan/waiver/LATEFEE.cbl
LATEFEE: 1 change, 1 difference in what the program does

Line 121
  +  121  IF PM-DAYS-LATE > 365
  +  122      MOVE 0 TO WS-FEE
  +  123  END-IF
  With
    PAYMENTS record 1, PM-LOAN-ID = '000001'
    PAYMENTS record 1, PM-AMOUNT = 1.00   (0.01 or more)
    PAYMENTS record 1, PM-DAYS-LATE = 390   (366 or more)
    PAYMENTS record 1, PM-CHANNEL = 'A'
    LOANS record 1, LN-ID = 000001
    LOANS record 1, LN-BALANCE = 1.00
    LOANS record 1, LN-FEES = 1.00
  Result
    LOANS record 1, LN-BALANCE: before 5.00, after 0.00
    LOANS record 1, LN-FEES: before 6.00, after 1.00
    LOANS record 1, LN-LATE-COUNT: before 2, after 1
    NOTICES: before 1 record, after 0
  Limits hold with the rest of the input as shown.
  Confirmed: both versions were run in GnuCOBOL.
```

- Each change gets its own input. When several only matter together, it says so.
- "366 or more" is measured: it is where the difference stops when everything else stays as shown.
- Rules that depend on what was read before, such as "after 20 records" or "once the total passes
  25,000", are reached by adding records.
- Comments, layout and names are compared first. When nothing else changed, it says so without a search.
- When it finds nothing, it says what it tried. A new condition that was never true is reported as
  "not settled", never as harmless.

`cobolden diff --git main -I copybooks` looks at every program that your branch changed, by itself or
through a copybook, against the commit where the branch left `main`. Moved programs are followed; new
and deleted ones are listed. As a check on pull requests, it writes the result as a comment:

```yaml
permissions:
  contents: read
  pull-requests: write
steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0
  - uses: DagueG/cobolden/diff@main
    with:
      copy: src/copybooks
```

The check passes when a difference is shown, since most changes are meant to change something. It fails
when a change is not settled or a program could not be compared. `fail-on` changes that.

### How often it finds the difference

An AI agent that knew nothing of how the tool works wrote two sets of edits to real programs: rules
added, limits moved, resets dropped, refactorings that change nothing. For each it gave an input that
shows the difference. The tool was given one minute for each edit.

| | Changes shown | Confirmed in GnuCOBOL | False alarms |
|---|---|---|---|
| First set, first run | 43 of 48 | 43 | 5 of 12 |
| First set, now | 46 of 48 | 44 | 0 of 12 |
| Second set, first run | 23 of 32 | 21 | 0 of 8 |
| Second set, now | 30 of 32 | 30 | 0 of 8 |

The first run on each set was made with the code as it stood before anyone looked at the edits. Four
of those runs crashed, one of them after 20 minutes. The five false alarms were refactorings in
several places, of which the tool judged one part without the others; it now looks at the whole. The
misses were then used to improve the search, so **expect the first-run numbers on your programs**,
not the later ones. On 4 of the 20 edits that change nothing, it now answers "not settled", and one
of the 46 is found in some runs and not in others. The edits, the answers and both runs are in
[bench/edits](bench/edits).

Of 538 changes that people made in 15 public repositories, it could compare 438, from 13 of them,
with 25 seconds for each. It found a difference in 251, 229 of them confirmed in GnuCOBOL. Of the 22
others, GnuCOBOL refuses 7, on 5 it does not agree with our interpreter, and 10 change a query. In
13 changes only names were new, in 153 no difference was found, and 21 are not settled. These same
changes served to improve the tool: at first it found 200 differences, 129 of them confirmed, and
could not settle 91. Nobody had written the right answers down for these, and two repositories,
openjensen and Cobol-Projects, make up 46 % of them. Some examples, with what their author wrote,
are on [the page](https://dagueg.github.io/cobolden/), and all of them in
[bench/history](bench/history/results.json).

## Tests for a program that has none

```console
$ cobolden generate examples/loan/LATEFEE.cbl
LATEFEE: 25 tests
  lines     57/57  (100.0 %, from GnuCOBOL's trace)
  branches  26/26  (100.0 %)
  mistakes  106/119 small changes to the program make a test fail  (89 %)
  written to LATEFEE.tests.json and LATEFEE.tests.html
```

It searches for inputs that take every branch, runs them under GnuCOBOL and records what the
program does. From then on you can change the program, or rewrite it in another language, and see
which of the recorded results no longer hold.

The page it writes is the listing of the program. Pick a line to see which tests reach it, or
a test to see its inputs, its results and the lines it runs.

![The report: a listing on the left, one test on the right](docs/report.png)

The page itself is in [docs/sample](docs/sample/CBTRN02C.tests.html).

## Checking a rewrite

`examples/loan` holds the same small program in COBOL, Python and Java. The Java one is wrong
in three places. We put two of them there. The third was ours, and the tests found it.

```console
$ cobolden verify LATEFEE.tests.json java LateFee.java
case-015 differs (made for line 118: WS-FEE >= 5)
    LOANS record 1, LN-BALANCE: expected -996.37, got -996.38
    LOANS record 1, LN-FEES: expected 13.63, got 13.62
    NOTICES record 1, NT-FEE: expected '    12.63', got '    12.62'
case-018 differs (made for line 83: the key matches record 2 of LOANS, other LN-BALANCE)
    LOANS record 1, LN-BALANCE: expected 4.01, got -999999995.99
case-022 differs (made for line 107: PM-DAYS-LATE equal to 30, other PM-AMOUNT)
    LOANS record 1, LN-BALANCE: expected -7679.55, got -7504.55
    LOANS record 1, LN-FEES: expected 98.22, got 273.22
    NOTICES record 1, NT-FEE: expected '    97.22', got '   272.22'
21 of 24 tests give the COBOL result; 1 need a system failure and were skipped
```

- `case-022`: `days < 30` where the COBOL says `<= 30`.
- `case-015`: `HALF_EVEN` rounds 2.5 to 2, COBOL's `ROUNDED` gives 3.
- `case-018`: a COBOL field drops the digits that do not fit after every statement.
  `BigDecimal` keeps them until the record is written.

These are the usual ways a rewrite goes wrong, so cobolden looks for them on purpose. It puts
small mistakes into the program one at a time: a limit off by one, a rounding left out, a
result cut too late, a statement missing. When no test notices, it searches for one that does.

The rewrite can be in any language. It runs as a command in a folder that holds the input
files as plain fixed-length records, and its files, output and exit code are compared field by
field with the originals. When all of them pass, `verify` lists what the tests do not cover, so that a
pass is not taken for more than it is. [docs/translation.md](docs/translation.md) has the details.

### COBOL to Java with Hagane COBOL

[Hagane COBOL](https://github.com/yutaro-sakamoto/Hagane-COBOL) translates COBOL to Java.
With `--cobj`, cobolden runs it on the program and checks the Java that comes out:

```console
$ cobolden verify CBTRN03C.tests.json --cobj CBTRN03C.cbl -I copybooks
```

Indexed and relative files, dates, parameters and missing subprograms are taken care of. A failure is
shown on the fields of your own files, so you know which of your programs a translation changes, and
where, before it goes to production.

On 29 December 2026, all 66 tests run on 11 batch programs of AWS CardDemo passed with Hagane COBOL 3.1.0.

[opensource COBOL 4J](https://github.com/opensourcecobol/opensourcecobol4j), which Hagane COBOL was forked from,
works with the same option: cobolden uses the `cobj` it finds first on the `PATH`. For now it has the
problems below. They made 17 of the same 66 tests fail (at commit aa29477, on 25 December 2026), and are
all reported to its authors:

| Program | What its Java version does | Report |
|---|---|---|
| CBACT01C | Leaves its three output files empty: the last records are lost when a program ends without closing its files | [#952](https://github.com/opensourcecobol/opensourcecobol4j/issues/952) |
| CBACT04C, CBTRN02C, CBTRN03C | Lose their last records in the same way, or leave a file locked, when they stop on an error | [#952](https://github.com/opensourcecobol/opensourcecobol4j/issues/952) |
| CBTRN02C | Ends with code 0 instead of 4 after refusing transactions | [#954](https://github.com/opensourcecobol/opensourcecobol4j/issues/954) |
| CBTRN02C | Refuses a valid transaction, because minus zero is not equal to zero | [#955](https://github.com/opensourcecobol/opensourcecobol4j/issues/955) |
| CBTRN03C | Prints the sign of the totals in another column | [#951](https://github.com/opensourcecobol/opensourcecobol4j/issues/951) |
| CSUTLDTC | Stops with an exception when it compares a code with `X'00…'` | [#953](https://github.com/opensourcecobol/opensourcecobol4j/issues/953) |

To run it again: `bench/cobj/run.py`.

## Install

You need Python 3.11 or later, GnuCOBOL 3 and a C compiler. Nothing is sent anywhere: programs and
data stay on your machine.

```console
$ sudo apt install gnucobol3 gcc pipx
$ pipx install git+https://github.com/DagueG/cobolden
```

## Commands

| | |
|---|---|
| `cobolden diff OLD.cbl NEW.cbl -I copybooks` | find an input on which two versions differ |
| `cobolden diff --git REF` | the same for every program changed since a commit or a branch |
| `cobolden generate PROG.cbl -I copybooks` | find tests and record the results |
| `cobolden check PROG.cbl PROG.tests.json -I copybooks` | replay them on a changed program |
| `cobolden verify PROG.tests.json COMMAND` | replay them on a rewrite |
| `cobolden verify PROG.tests.json --cobj PROG.cbl -I copybooks` | the same, on the Java that Hagane COBOL makes of the program |
| `cobolden mcp` | offer all this to a coding agent, over the Model Context Protocol |

The suite is a JSON file made to be committed. The same program always gives the same suite,
unless the search runs out of time.

To replay a suite in GitHub Actions:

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
| Batch | 16 | 99.5 % (2,046 of 2,057) | 97.9 % (659 of 673) | 80 % (2,207 of 2,765) |
| Online | 22 | 90.8 % (5,905 of 6,503) | 85.7 % (2,178 of 2,540) | 85 % (6,149 of 7,219) |

- Lines come from GnuCOBOL's trace, over the tests that both sides agree on: 1,072 of 1,080.
- Large screens are the weak point. `COACTUPC`, 4,000 lines and some thirty checked fields, stays at
  about 80 % of its lines, and varies from one run to the next. A longer search helps.
- The other 6 programs do not run: 3 need IBM's MQ copybooks, which CardDemo does not include, 2 are
  refused by GnuCOBOL and 1 walks through z/OS control blocks.
- Mistakes are counted in code that the tests reach. For `COACTUPC` they are a random sample of 310
  out of 1,615. Many that go unnoticed change nothing you could see, such as a value that is
  overwritten before anyone reads it.
- It found a real defect along the way: `COMEN01C` reads entry 0 of a table that starts at 1 when
  the option is left empty (line 136).

The interpreter was checked against the NIST COBOL-85 suite. Of its individual tests, 8,276 pass and
343 fail. Under the GnuCOBOL 3.1.2 of Ubuntu, which cannot compile some of the programs, 8,150 pass
and 321 fail. Of the 390 main programs, 327 end with the same totals on both sides, and 21 print none on either.

`bench/` has the scripts that produce these numbers, and the results.

## What it understands

- COBOL-85 with the usual IBM additions, fixed or free format, `COPY REPLACING`.
- Sequential, line sequential, relative and indexed files, `SORT` and `MERGE`. A file can be
  missing, empty, or fail at any operation. Reports written with `ADVANCING` are compared line by
  line, blank lines and new pages included.
- `EXEC CICS` (maps, files, `COMMAREA`, containers, `HANDLE`, `LINK`, `XCTL`, asynchronous tasks),
  `EXEC SQL` and `EXEC DLI`. Maps are read from their BMS source when the copybook is missing.
  Nothing has to be running: what the screen, the database or the called program answers is an
  input of the test.
- Programs called with `CALL`. If their source is not there, what they return is an input too.

It refuses Report Writer, the Communication Section and most uses of pointers, and says so.

## What it does not tell you

**Finding nothing is not a proof.** `diff` searches for a limited time. It prints how many inputs it
tried, and which new conditions it never saw true or false. `check` only replays recorded inputs: a
rule you add passes when none of them meets it, which is what `diff` is for.

**A subprogram is called once for each input.** What it remembers from one call to the next, such as a
file left open, is not tried.

**The tests record what the program does, not what it should do.** If the program has a bug,
the bug is in the expected results. That is what you want before a change or a rewrite, and it
does not replace someone who knows the business.

**The database is not simulated.** Queries get whatever answer the search chooses. When the text of a
statement changes, `diff` shows it as a difference and leaves its effect for you to judge.

**Input files must keep their format.** When a record that a program reads, a key or a parameter
changes length, the two versions cannot be given the same input, and `diff` says so. Output files may
change.

**It runs the programs.** They are compiled and run on your machine, in a temporary folder. Files
opened by an absolute path are moved to that folder, system routines such as `SYSTEM` or
`CBL_DELETE_FILE` are replaced by a stand-in that does nothing, and writing anywhere else is
blocked. For code you do not trust, use a container all the same.

**GnuCOBOL is not Enterprise COBOL.** Results come from GnuCOBOL in its IBM mode, in ASCII, with
`-fno-arithmetic-osvs`: that mode otherwise cuts intermediate results as the old OS/VS compiler did.
The order of letters and digits differs from EBCDIC, and so may anything the standard leaves open. When a field that should hold a number holds something else, compilers part ways. Runs that
calculate with such a field are left out. Lines that only compare or copy one are listed.

**Some inputs cannot happen in production.** Each screen and each answer is chosen freely, so a
test may show a state no user can reach.

**Missing branches may be dead code or just hard to reach.** `diff` says so when no jump of the
program leads to a change, or only a switch that nothing sets. Otherwise cobolden cannot tell which.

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

## Author

[Daniel Guedj](https://github.com/DagueG), freelance AI and automation engineer in France.
The code was written with [Claude Code](https://claude.com/product/claude-code), an AI coding agent. That is why the
results are checked against GnuCOBOL and the NIST suite, and why the first runs are published next to
the later ones.

Questions and programs it gets wrong are welcome in the [issues](https://github.com/DagueG/cobolden/issues).

## License

Apache 2.0, with two exceptions for lines quoted from other projects:

- Patches of `bench/edits` and the sample report quote [AWS CardDemo](https://github.com/aws-samples/aws-mainframe-modernization-carddemo),
  Apache 2.0.
- Patches of `bench/edits/second` marked `"application": "cbsa"` quote the
  [CICS bank sample](https://github.com/cicsdev/cics-banking-sample-application-cbsa) of IBM, and stay under its
  license, the Eclipse Public License 2.0. The program sources were removed from that repository in 2026; they are
  in its history.

The NIST COBOL-85 suite is not included.
