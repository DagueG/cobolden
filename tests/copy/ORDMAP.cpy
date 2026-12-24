       01  ORDMAPI.
           02  FILLER      PIC X(12).
           02  ORDIDL      PIC S9(4) COMP.
           02  ORDIDF      PIC X.
           02  ORDIDI      PIC X(6).
           02  QTYL        PIC S9(4) COMP.
           02  QTYF        PIC X.
           02  QTYI        PIC X(3).
           02  MSGL        PIC S9(4) COMP.
           02  MSGF        PIC X.
           02  MSGI        PIC X(40).
       01  ORDMAPO REDEFINES ORDMAPI.
           02  FILLER      PIC X(12).
           02  FILLER      PIC X(3).
           02  ORDIDO      PIC X(6).
           02  FILLER      PIC X(3).
           02  QTYO        PIC X(3).
           02  FILLER      PIC X(3).
           02  MSGO        PIC X(40).
