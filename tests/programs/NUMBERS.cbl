       IDENTIFICATION DIVISION.
       PROGRAM-ID. NUMBERS.
      * Arithmetic, storage formats and edited pictures.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01  A-ZONED         PIC S9(5)V99 VALUE -123.45.
       01  A-PACKED        PIC S9(5)V99 COMP-3 VALUE 67.891.
       01  A-BINARY        PIC S9(4) COMP VALUE -9999.
       01  A-NATIVE        PIC S9(9) COMP-5 VALUE 2000000000.
       01  A-SMALL         PIC 9(2) VALUE 98.
       01  A-VIEW REDEFINES A-SMALL PIC X(2).
       01  E-MONEY         PIC $$,$$9.99CR.
       01  E-STARS         PIC ***,**9.99-.
       01  E-FLOAT         PIC ----9.9.
       01  E-SLASH         PIC 99/99/9999.
       01  E-ZERO          PIC Z(5).
       01  R-VALUE         PIC S9(5)V9.
       01  Q               PIC 9(3).
       01  R               PIC 9(3).
       PROCEDURE DIVISION.
       MAIN-P.
           ADD A-ZONED A-PACKED GIVING R-VALUE ROUNDED
           DISPLAY 'SUM ' R-VALUE
           COMPUTE R-VALUE = A-ZONED * A-PACKED / 7
           DISPLAY 'PRODUCT ' R-VALUE
           MOVE A-ZONED TO E-MONEY E-STARS E-FLOAT E-ZERO
           DISPLAY E-MONEY '|' E-STARS '|' E-FLOAT '|' E-ZERO '|'
           MOVE 24122026 TO E-SLASH
           DISPLAY E-SLASH
           ADD 5 TO A-SMALL
           DISPLAY 'CUT ' A-SMALL
           ADD 98 TO A-SMALL
               ON SIZE ERROR DISPLAY 'KEPT ' A-VIEW
               NOT ON SIZE ERROR DISPLAY 'FITS ' A-VIEW
           END-ADD
           DIVIDE 1000 BY 7 GIVING Q REMAINDER R
           DISPLAY Q ' ' R
           SUBTRACT 1 FROM A-BINARY
           DISPLAY A-BINARY ' ' A-NATIVE
           COMPUTE R-VALUE ROUNDED = 2 ** 0.5
           DISPLAY R-VALUE
           MOVE 'AB' TO A-VIEW
           IF A-SMALL IS NUMERIC DISPLAY 'NUMERIC'
           ELSE DISPLAY 'NOT NUMERIC' END-IF
           STOP RUN.
