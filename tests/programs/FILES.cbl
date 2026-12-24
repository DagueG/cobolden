       IDENTIFICATION DIVISION.
       PROGRAM-ID. FILES.
      * An indexed file, a sort and a control break.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT STOCK ASSIGN TO STOCKF ORGANIZATION IS INDEXED
               ACCESS MODE IS DYNAMIC RECORD KEY IS ST-KEY
               FILE STATUS IS FS.
           SELECT WORK-FILE ASSIGN TO WORKF.
           SELECT LISTING ASSIGN TO LISTF.
       DATA DIVISION.
       FILE SECTION.
       FD  STOCK.
       01  ST-REC.
           05  ST-KEY      PIC X(3).
           05  ST-AREA     PIC X.
           05  ST-QTY      PIC 9(3).
       SD  WORK-FILE.
       01  WK-REC.
           05  WK-AREA     PIC X.
           05  WK-QTY      PIC 9(3).
           05  WK-KEY      PIC X(3).
       FD  LISTING.
       01  LS-REC          PIC X(20).
       WORKING-STORAGE SECTION.
       01  FS              PIC XX.
       01  DONE            PIC X VALUE 'N'.
       01  LAST-AREA       PIC X VALUE SPACE.
       01  TOTAL           PIC 9(4) VALUE 0.
       PROCEDURE DIVISION.
       MAIN-P.
           OPEN I-O STOCK
           DISPLAY 'OPEN ' FS
           IF FS = '35'
               OPEN OUTPUT STOCK CLOSE STOCK OPEN I-O STOCK
           END-IF
           MOVE 'C03A010' TO ST-REC PERFORM PUT
           MOVE 'A01B020' TO ST-REC PERFORM PUT
           MOVE 'B02A030' TO ST-REC PERFORM PUT
           MOVE 'A01Z999' TO ST-REC PERFORM PUT
           MOVE 'B02' TO ST-KEY
           READ STOCK INVALID KEY DISPLAY 'LOST' END-READ
           ADD 5 TO ST-QTY
           REWRITE ST-REC
           MOVE 'B' TO ST-KEY
           START STOCK KEY IS NOT LESS THAN ST-KEY
           READ STOCK NEXT RECORD AT END DISPLAY 'END' END-READ
           DISPLAY 'NEXT ' ST-REC ' ' FS
           CLOSE STOCK
           SORT WORK-FILE ON ASCENDING KEY WK-AREA
               ON DESCENDING KEY WK-QTY
               INPUT PROCEDURE IS LOAD-IT OUTPUT PROCEDURE IS PRINT-IT
           STOP RUN.
       PUT.
           WRITE ST-REC INVALID KEY DISPLAY 'TWICE ' ST-KEY ' ' FS
           END-WRITE.
       LOAD-IT.
           OPEN INPUT STOCK
           PERFORM UNTIL DONE = 'Y'
               READ STOCK NEXT RECORD AT END MOVE 'Y' TO DONE
               NOT AT END
                   MOVE ST-AREA TO WK-AREA MOVE ST-QTY TO WK-QTY
                   MOVE ST-KEY TO WK-KEY RELEASE WK-REC
               END-READ
           END-PERFORM
           CLOSE STOCK.
       PRINT-IT.
           OPEN OUTPUT LISTING
           MOVE 'N' TO DONE
           PERFORM UNTIL DONE = 'Y'
               RETURN WORK-FILE AT END MOVE 'Y' TO DONE
               NOT AT END
                   IF WK-AREA NOT = LAST-AREA AND LAST-AREA NOT = SPACE
                       PERFORM BREAK-IT
                   END-IF
                   MOVE WK-AREA TO LAST-AREA
                   ADD WK-QTY TO TOTAL
                   MOVE WK-REC TO LS-REC
                   WRITE LS-REC
               END-RETURN
           END-PERFORM
           PERFORM BREAK-IT
           CLOSE LISTING.
       BREAK-IT.
           MOVE SPACES TO LS-REC
           STRING 'TOTAL ' LAST-AREA ' ' TOTAL DELIMITED BY SIZE
               INTO LS-REC
           WRITE LS-REC
           MOVE 0 TO TOTAL.
