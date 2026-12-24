       IDENTIFICATION DIVISION.
       PROGRAM-ID. ORDERS.
      * A small CICS and DB2 screen: change the quantity of an order.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01  WS-RESP         PIC S9(8) COMP.
       01  WS-MESSAGE      PIC X(40) VALUE SPACES.
       01  HV-ID           PIC X(6).
       01  HV-STATE        PIC X.
       01  HV-QTY          PIC S9(4) COMP.
       01  WS-AREA.
           05  WS-VISITS   PIC 9(2).
           05  WS-LAST-ID  PIC X(6).
       COPY ORDMAP.
       COPY DFHAID.
           EXEC SQL INCLUDE SQLCA END-EXEC.
       LINKAGE SECTION.
       01  DFHCOMMAREA     PIC X(8).
       PROCEDURE DIVISION.
       MAIN-P.
           IF EIBCALEN = 0
               MOVE 0 TO WS-VISITS
               MOVE LOW-VALUES TO ORDMAPO
               MOVE 'TYPE AN ORDER' TO WS-MESSAGE
               PERFORM SEND-IT
           END-IF
           MOVE DFHCOMMAREA TO WS-AREA
           ADD 1 TO WS-VISITS
           EVALUATE EIBAID
               WHEN DFHPF3
                   EXEC CICS XCTL PROGRAM('MENU') END-EXEC
               WHEN DFHENTER
                   PERFORM CHANGE-ORDER
               WHEN OTHER
                   MOVE 'WRONG KEY' TO WS-MESSAGE
           END-EVALUATE
           PERFORM SEND-IT.
       CHANGE-ORDER.
           EXEC CICS RECEIVE MAP('ORDMAP') INTO(ORDMAPI)
               RESP(WS-RESP) END-EXEC
           IF ORDIDI = SPACES OR LOW-VALUES
               MOVE 'ORDER IS MISSING' TO WS-MESSAGE
           ELSE IF QTYI IS NOT NUMERIC
               MOVE 'QUANTITY IS NOT A NUMBER' TO WS-MESSAGE
           ELSE
               MOVE ORDIDI TO HV-ID WS-LAST-ID
               EXEC SQL SELECT STATE INTO :HV-STATE FROM ORDERS
                   WHERE ID = :HV-ID END-EXEC
               EVALUATE TRUE
                   WHEN SQLCODE = 100
                       MOVE 'NO SUCH ORDER' TO WS-MESSAGE
                   WHEN SQLCODE < 0
                       MOVE 'DATABASE PROBLEM' TO WS-MESSAGE
                   WHEN HV-STATE = 'S'
                       MOVE 'ALREADY SHIPPED' TO WS-MESSAGE
                   WHEN OTHER
                       MOVE QTYI TO HV-QTY
                       EXEC SQL UPDATE ORDERS SET QTY = :HV-QTY
                           WHERE ID = :HV-ID END-EXEC
                       MOVE 'DONE' TO WS-MESSAGE
               END-EVALUATE.
       SEND-IT.
           MOVE WS-MESSAGE TO MSGO
           EXEC CICS SEND MAP('ORDMAP') FROM(ORDMAPO) ERASE END-EXEC
           EXEC CICS RETURN TRANSID('ORDR') COMMAREA(WS-AREA) END-EXEC.
