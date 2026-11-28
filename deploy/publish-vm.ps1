param(
    [string]$Subscription = '8248164e-4787-44fa-9358-06a0b7424b9f',
    [string]$ResourceGroup = 'loops-demo-rg',
    [string]$VmName = 'loops-demo-vm',
    [string]$Hostname = 'gita-pranjal.westus2.cloudapp.azure.com',
    [string]$Email = 'pranjal.carmel@gmail.com'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$release = Get-Date -Format 'yyyyMMddHHmmss'
$staging = Join-Path $root '.demo/deploy'
New-Item -ItemType Directory -Path $staging -Force | Out-Null
$archive = Join-Path $staging "gita-$release.tar.gz"
tar -czf $archive --exclude=__pycache__ --exclude='*.pyc' -C $root src deploy pyproject.toml constraints.txt README.md LICENSE
if ($LASTEXITCODE -ne 0) { throw 'Packaging failed.' }
$hash = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLowerInvariant()
$encoded = [Convert]::ToBase64String([IO.File]::ReadAllBytes($archive))
$target = "/opt/gita/releases/$release"
function Invoke-RemoteScript([string[]]$Lines, [string]$Marker) {
    $scriptFile = Join-Path $staging "run-command-$release.sh"
    [IO.File]::WriteAllText($scriptFile, ($Lines -join "`n") + "`n", [Text.UTF8Encoding]::new($false))
    $result = az vm run-command invoke --subscription $Subscription --resource-group $ResourceGroup --name $VmName --command-id RunShellScript --scripts "@$scriptFile" --output json
    if ($LASTEXITCODE -ne 0) { throw 'Azure Run Command failed.' }
    $messages = (($result | ConvertFrom-Json).value.message -join "`n")
    Write-Output $messages
    if (!$messages.Contains($Marker)) { throw "Remote acknowledgement missing: $Marker" }
}
$parts = [Collections.Generic.List[string]]::new()
for ($offset = 0; $offset -lt $encoded.Length; $offset += 120000) {
    $part = "/tmp/gita-$release-part-$($parts.Count)"
    $chunk = $encoded.Substring($offset, [Math]::Min(120000, $encoded.Length - $offset))
    $marker = "GITA_PART_$($parts.Count)_READY"
    Invoke-RemoteScript @('set -eu', "printf '%s' '$chunk' > '$part'", "echo '$marker'") $marker
    $parts.Add($part)
}
$partPaths = ($parts | ForEach-Object { "'$_'" }) -join ' '
$script = @(
    'set -eu',
    "install -d -m 755 '$target'",
    "cat $partPaths | base64 -d > '/tmp/gita-$release.tar.gz'",
    "printf '%s  %s\n' '$hash' '/tmp/gita-$release.tar.gz' | sha256sum -c -",
    "tar -xzf '/tmp/gita-$release.tar.gz' -C '$target'",
    "bash '$target/deploy/install-vm.sh' '$target' '$Hostname' '$Email'"
)
Invoke-RemoteScript $script 'GITA_DEPLOYED'
Write-Output "Release $release finished. Archive SHA256: $hash"