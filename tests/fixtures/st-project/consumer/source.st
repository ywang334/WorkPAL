PROGRAM PLC_Main
VAR
    Source : FB_Source;
    OutputValue : REAL;
END_VAR
Source(InputValue := 10.0);
OutputValue := Source.Result;
END_PROGRAM
