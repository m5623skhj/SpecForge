param(
    [string]$Python = "python",
    [switch]$Live
)

$ErrorActionPreference = "Stop"
$previousKey = $env:OPENAI_API_KEY
$secret = $null
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    $arguments = @("-B", "-X", "utf8", "-m", "specforge.control_comparison")
    if ($Live) {
        # The local file is a Windows DPAPI SecureString, never a bearer token.
        $stored = (Get-Content -LiteralPath ".specforge/openai.key" -Raw).Trim()
        if (-not $stored.StartsWith("01000000d08c9ddf")) {
            throw "Expected a Windows DPAPI encrypted .specforge/openai.key file."
        }
        $secret = ConvertTo-SecureString -String $stored
        $env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new("", $secret).Password
        if (-not $env:OPENAI_API_KEY.StartsWith("sk-")) {
            throw "Unexpected decrypted OpenAI key format."
        }
        $arguments += "--live"
    }
    & $Python @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Control comparison failed (exit $LASTEXITCODE)."
    }
}
finally {
    $env:OPENAI_API_KEY = $previousKey
    if ($null -ne $secret) { $secret.Dispose() }
    Pop-Location
}
