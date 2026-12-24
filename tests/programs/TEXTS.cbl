       IDENTIFICATION DIVISION.
       PROGRAM-ID. TEXTS.
      * Text statements, tables and control flow.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01  LINE-IN         PIC X(30) VALUE 'RED,GREEN,,DARK BLUE'.
       01  PARTS.
           05  PART OCCURS 5 TIMES INDEXED BY PX PIC X(8).
       01  N               PIC 9(2) VALUE 0.
       01  K               PIC 9(2) VALUE 0.
       01  AT-CHAR         PIC 9(2) VALUE 1.
       01  OUT             PIC X(40) VALUE SPACES.
       01  SCORES.
           05  SCORE OCCURS 4 TIMES ASCENDING KEY IS SC-ID
               INDEXED BY SX.
               10  SC-ID   PIC 9(2).
               10  SC-NAME PIC X(4).
       COPY WORDS REPLACING ==:PRE:== BY ==MY==.
       PROCEDURE DIVISION.
       MAIN-P.
           UNSTRING LINE-IN DELIMITED BY ',' INTO PART(1) PART(2)
               PART(3) PART(4) TALLYING IN N
           DISPLAY N ' ' PARTS '|'
           PERFORM VARYING PX FROM 1 BY 1 UNTIL PX > 4
               STRING PART(PX) DELIMITED BY SPACE '/' DELIMITED BY SIZE
                   INTO OUT WITH POINTER AT-CHAR
           END-PERFORM
           DISPLAY OUT '|'
           INSPECT LINE-IN TALLYING K FOR ALL 'E' AFTER INITIAL ','
               REPLACING ALL ',' BY ';' LEADING 'R' BY 'B'
           DISPLAY K ' ' LINE-IN '|'
           INSPECT LINE-IN CONVERTING 'ABCDE' TO 'abcde'
           DISPLAY LINE-IN(1:9) '|' FUNCTION UPPER-CASE(LINE-IN(1:4))
           MOVE '10TEN 20TWEN30THIR40FORT' TO SCORES
           SEARCH ALL SCORE AT END DISPLAY 'NONE'
               WHEN SC-ID(SX) = 30 DISPLAY 'FOUND ' SC-NAME(SX)
           END-SEARCH
           PERFORM STEP-A THRU STEP-C
           EVALUATE TRUE ALSO K
               WHEN MY-YES ALSO 1 THRU 3 DISPLAY 'FIRST'
               WHEN ANY ALSO NOT 3 DISPLAY 'SECOND'
               WHEN OTHER DISPLAY 'OTHER'
           END-EVALUATE
           STOP RUN.
       STEP-A.
           SET MY-YES TO TRUE
           IF K = 3 GO TO STEP-C.
       STEP-B.
           DISPLAY 'NOT HERE'.
       STEP-C.
           DISPLAY 'STEP C ' MY-FLAG.
