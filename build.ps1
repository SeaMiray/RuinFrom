param(
    [string]$Blender = "blender",
    [ValidateSet('x86_64-pc-windows-msvc', 'x86_64-pc-windows-gnu')]
    [string]$Target = 'x86_64-pc-windows-msvc'
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$stage = $null
Push-Location $root
try {
    & cargo build --release --locked --target $Target
    if ($LASTEXITCODE) { throw "Rust build failed ($LASTEXITCODE)" }

    $rawMetadata = & cargo metadata --format-version 1 --locked --filter-platform $Target
    if ($LASTEXITCODE) { throw "Cargo metadata failed ($LASTEXITCODE)" }
    $metadata = $rawMetadata | ConvertFrom-Json
    $dll = Join-Path $metadata.target_directory "$Target\release\ruinfrom_core.dll"
    $localDll = Join-Path $root 'addon\ruinfrom_core.dll'
    $buildHash = (Get-FileHash -LiteralPath $dll).Hash
    $localHash = if (Test-Path -LiteralPath $localDll) { (Get-FileHash -LiteralPath $localDll).Hash } else { '' }
    if ($localHash -ne $buildHash) {
        try {
            Copy-Item -LiteralPath $dll -Destination $localDll
        } catch [System.IO.IOException] {
            Write-Warning 'The source-folder DLL could not be refreshed. The ZIP will use the newly built DLL.'
        }
    }
    $output = (New-Item -ItemType Directory -Force 'dist').FullName
    $stage = (New-Item -ItemType Directory (Join-Path $output ([guid]::NewGuid().ToString('N')))).FullName
    $extension = (New-Item -ItemType Directory (Join-Path $stage 'extension')).FullName
    $zipDirectory = (New-Item -ItemType Directory (Join-Path $stage 'package')).FullName
    Get-ChildItem -LiteralPath 'addon' -File -Exclude 'ruinfrom_core.dll' | Copy-Item -Destination $extension
    Copy-Item -LiteralPath $dll -Destination $extension
    $source = (New-Item -ItemType Directory (Join-Path $extension 'native-source')).FullName
    Copy-Item -LiteralPath 'Cargo.toml','Cargo.lock' -Destination $source
    Copy-Item -LiteralPath 'core' -Destination $source -Recurse

    $notices = (New-Item -ItemType Directory (Join-Path $extension 'licenses')).FullName
    foreach ($pkg in $metadata.packages) {
        if (-not $pkg.source) { continue }
        $directory = (New-Item -ItemType Directory (Join-Path $notices "$($pkg.name)-$($pkg.version)")).FullName
        "$($pkg.name) $($pkg.version) ($($pkg.license))" | Set-Content -LiteralPath (Join-Path $directory 'NOTICE.txt')
        Get-ChildItem -LiteralPath (Split-Path $pkg.manifest_path) -File |
            Where-Object Name -Match '^(LICENSE|COPYING|NOTICE)' |
            Copy-Item -Destination $directory
    }

    & $Blender --command extension build --source-dir $extension --output-dir $zipDirectory
    if ($LASTEXITCODE) { throw "Extension build failed ($LASTEXITCODE)" }
    $zip = Get-ChildItem -LiteralPath $zipDirectory -File -Filter '*.zip'
    if (@($zip).Count -ne 1) { throw 'Extension build did not produce one ZIP file' }
    & $Blender --command extension validate $zip.FullName
    if ($LASTEXITCODE) { throw "Extension validation failed ($LASTEXITCODE)" }
    Move-Item -LiteralPath $zip.FullName -Destination $output -Force
    Write-Output (Join-Path $output $zip.Name)
} finally {
    if ($stage) {
        $resolved = (Resolve-Path -LiteralPath $stage).Path
        if ((Split-Path $resolved) -eq $output -and (Split-Path $resolved -Leaf) -match '^[a-f0-9]{32}$') {
            Remove-Item -LiteralPath $resolved -Recurse
        }
    }
    Pop-Location
}
