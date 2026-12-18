param(
    [double]$Hours = 8
)

$ErrorActionPreference = "Stop"

$source = @"
using System;
using System.Runtime.InteropServices;

public static class PowerState {
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint SetThreadExecutionState(uint executionState);

    public static uint KeepAwake() {
        return SetThreadExecutionState(0x80000001u);
    }

    public static uint Clear() {
        return SetThreadExecutionState(0x80000000u);
    }
}
"@

Add-Type -TypeDefinition $source -ErrorAction Stop
$deadline = (Get-Date).AddHours([Math]::Max($Hours, 0.25))

try {
    while ((Get-Date) -lt $deadline) {
        # PowerShell 5.1 无法把最高位为 1 的 UInt32 稳定传给 P/Invoke，
        # 因此标志位完全封装在 C# 无参方法内。
        [void][PowerState]::KeepAwake()
        Start-Sleep -Seconds 60
    }
}
finally {
    [void][PowerState]::Clear()
}
