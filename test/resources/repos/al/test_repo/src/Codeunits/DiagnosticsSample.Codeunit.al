// Intentionally broken file for testing diagnostics: references an undeclared identifier.
codeunit 50002 DiagnosticsSample
{
    procedure Broken(): Integer
    begin
        exit(UndeclaredDiagnosticsIdentifier);
    end;
}
