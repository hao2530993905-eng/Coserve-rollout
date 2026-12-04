# 按配置启动公开任务采集，并转发筛选、续采和离线检查参数。
param(
    [switch]$Probe,
    [switch]$Validate,
    [switch]$Export,
    [switch]$Status,
    [switch]$List,
    [switch]$MissingOnly,
    [switch]$Restart,
    [string]$Dataset,
    [string]$Split,
    [string]$File,
    [int]$Count,
    [int]$MaxScan,
    [string]$Config,
    [string[]]$Only,
    [string]$Output
)

$ErrorActionPreference = 'Stop'
if (@($Probe, $Validate, $Export, $Status, $List | Where-Object { $_ }).Count -gt 1) {
    throw 'Probe、Validate、Export、Status、List 只能选择一个。'
}
$collectorArgs = @('-X', 'utf8', (Join-Path $PSScriptRoot 'collect_tasks.py'))
if ($Probe) {
    $collectorArgs += '--probe'
} elseif ($Validate) {
    $collectorArgs += '--validate'
} elseif ($Export) {
    $collectorArgs += '--export'
} elseif ($Status) {
    $collectorArgs += '--status'
} elseif ($List) {
    $collectorArgs += '--list'
} else {
    $collectorArgs += '--run'
}
if ($Only) {
    $collectorArgs += '--only'
    $collectorArgs += $Only
}
if ($MissingOnly) { $collectorArgs += '--missing-only' }
if ($Restart) { $collectorArgs += '--restart' }
if ($Dataset) { $collectorArgs += @('--dataset', $Dataset) }
if ($Split) { $collectorArgs += @('--split', $Split) }
if ($File) { $collectorArgs += @('--file', $File) }
if ($PSBoundParameters.ContainsKey('Count')) { $collectorArgs += @('--count', $Count) }
if ($PSBoundParameters.ContainsKey('MaxScan')) { $collectorArgs += @('--max-scan', $MaxScan) }
if ($Config) { $collectorArgs += @('--config', $Config) }
if ($Output) { $collectorArgs += @('--output', $Output) }
& python @collectorArgs
exit $LASTEXITCODE
