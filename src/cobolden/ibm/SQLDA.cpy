      * Descriptor for dynamic SQL.
       01  SQLDA.
           05  SQLDAID                    PIC X(8).
           05  SQLDABC                    PIC S9(9) COMP-5.
           05  SQLN                       PIC S9(4) COMP-5.
           05  SQLD                       PIC S9(4) COMP-5.
           05  SQLVAR                     OCCURS 1 TIMES.
               10  SQLTYPE                PIC S9(4) COMP-5.
               10  SQLLEN                 PIC S9(4) COMP-5.
               10  SQLDATA                POINTER.
               10  SQLIND                 POINTER.
               10  SQLNAME                PIC X(32).
