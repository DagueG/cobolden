       IDENTIFICATION DIVISION.
       PROGRAM-ID. LATEFEE.
      *----------------------------------------------------------------
      * Reads the instalments of the day, charges a fee on the late
      * ones and brings the loan balance up to date.
      *----------------------------------------------------------------
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT PAYMENTS ASSIGN TO PAYMENTS
               ORGANIZATION IS SEQUENTIAL
               FILE STATUS IS WS-PAY-STATUS.
           SELECT LOANS ASSIGN TO LOANS
               ORGANIZATION IS INDEXED
               ACCESS MODE IS RANDOM
               RECORD KEY IS LN-ID
               FILE STATUS IS WS-LOAN-STATUS.
           SELECT NOTICES ASSIGN TO NOTICES
               ORGANIZATION IS SEQUENTIAL
               FILE STATUS IS WS-NOTE-STATUS.
       DATA DIVISION.
       FILE SECTION.
       FD  PAYMENTS.
       01  PAYMENT-RECORD.
           05  PM-LOAN-ID           PIC X(6).
           05  PM-AMOUNT            PIC S9(7)V99 COMP-3.
           05  PM-DAYS-LATE         PIC 9(3).
           05  PM-CHANNEL           PIC X.
               88  PM-BY-BRANCH     VALUE 'B'.
               88  PM-BY-TRANSFER   VALUE 'T'.
       FD  LOANS.
       01  LOAN-RECORD.
           05  LN-ID                PIC X(6).
           05  LN-CLASS             PIC X.
               88  LN-STANDARD      VALUE 'S'.
               88  LN-PREFERRED     VALUE 'P'.
           05  LN-BALANCE           PIC S9(9)V99 COMP-3.
           05  LN-FEES              PIC S9(5)V99 COMP-3.
           05  LN-LATE-COUNT        PIC 9(2).
       FD  NOTICES.
       01  NOTICE-RECORD.
           05  NT-LOAN-ID           PIC X(6).
           05  NT-TEXT              PIC X(24).
           05  NT-FEE               PIC ZZ,ZZ9.99-.
       WORKING-STORAGE SECTION.
       01  WS-PAY-STATUS            PIC XX.
       01  WS-LOAN-STATUS           PIC XX.
       01  WS-NOTE-STATUS           PIC XX.
       01  WS-END-OF-PAYMENTS       PIC X VALUE 'N'.
           88  END-OF-PAYMENTS      VALUE 'Y'.
       01  WS-RATE                  PIC V9(4).
       01  WS-FEE                   PIC S9(5)V99 COMP-3.
       01  WS-READ                  PIC 9(5) VALUE ZERO.
       01  WS-REFUSED               PIC 9(5) VALUE ZERO.
       PROCEDURE DIVISION.
       MAIN-LINE.
           OPEN INPUT PAYMENTS
           OPEN I-O LOANS
           OPEN OUTPUT NOTICES
           IF WS-PAY-STATUS NOT = '00' OR WS-LOAN-STATUS NOT = '00'
               DISPLAY 'CANNOT OPEN ' WS-PAY-STATUS ' ' WS-LOAN-STATUS
               MOVE 12 TO RETURN-CODE
               STOP RUN
           END-IF
           PERFORM READ-PAYMENT
           PERFORM ONE-PAYMENT UNTIL END-OF-PAYMENTS
           DISPLAY 'READ    ' WS-READ
           DISPLAY 'REFUSED ' WS-REFUSED
           IF WS-REFUSED > 0
               MOVE 4 TO RETURN-CODE
           END-IF
           CLOSE PAYMENTS LOANS NOTICES
           STOP RUN.

       READ-PAYMENT.
           READ PAYMENTS
               AT END SET END-OF-PAYMENTS TO TRUE
               NOT AT END ADD 1 TO WS-READ
           END-READ.

       ONE-PAYMENT.
           MOVE PM-LOAN-ID TO LN-ID
           READ LOANS
               INVALID KEY
                   MOVE 'UNKNOWN LOAN' TO NT-TEXT
                   PERFORM REFUSE
               NOT INVALID KEY
                   PERFORM POST-PAYMENT
           END-READ
           PERFORM READ-PAYMENT.

       POST-PAYMENT.
           IF PM-AMOUNT NOT > 0
               MOVE 'AMOUNT IS NOT POSITIVE' TO NT-TEXT
               PERFORM REFUSE
           ELSE
               MOVE ZERO TO WS-FEE
               IF PM-DAYS-LATE > 0
                   PERFORM COMPUTE-FEE
               END-IF
               SUBTRACT PM-AMOUNT FROM LN-BALANCE
               ADD WS-FEE TO LN-FEES LN-BALANCE
               REWRITE LOAN-RECORD
           END-IF.

       COMPUTE-FEE.
           EVALUATE TRUE
               WHEN PM-DAYS-LATE <= 5 AND LN-PREFERRED
                   MOVE ZERO TO WS-RATE
               WHEN PM-DAYS-LATE <= 30
                   MOVE .0125 TO WS-RATE
               WHEN PM-DAYS-LATE <= 90
                   MOVE .0350 TO WS-RATE
               WHEN OTHER
                   MOVE .0800 TO WS-RATE
           END-EVALUATE
           COMPUTE WS-FEE ROUNDED = PM-AMOUNT * WS-RATE
           IF WS-FEE < 5 AND WS-RATE > 0
               MOVE 5 TO WS-FEE
           END-IF
           IF PM-DAYS-LATE > 365
               MOVE 0 TO WS-FEE
           END-IF
           IF PM-BY-BRANCH
               ADD 1.50 TO WS-FEE
           END-IF
           IF WS-FEE > 0
               ADD 1 TO LN-LATE-COUNT
                   ON SIZE ERROR MOVE 99 TO LN-LATE-COUNT
               END-ADD
               MOVE 'LATE FEE CHARGED' TO NT-TEXT
               PERFORM WRITE-NOTICE
           END-IF.

       REFUSE.
           ADD 1 TO WS-REFUSED
           MOVE ZERO TO WS-FEE
           PERFORM WRITE-NOTICE.

       WRITE-NOTICE.
           MOVE PM-LOAN-ID TO NT-LOAN-ID
           MOVE WS-FEE TO NT-FEE
           WRITE NOTICE-RECORD.
