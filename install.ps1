# slopymemory installer for Windows (x64), no admin. Seven announced steps; a second run repairs what is missing and
# keeps the stores. It edits no registry key and neither your user nor the machine PATH: uv's own installer, run only
# when uv is missing, is told to leave PATH alone (UV_NO_MODIFY_PATH=1, as install.sh does); uv's folder then goes on
# this process's PATH only, for the steps after it. Runs on Windows PowerShell 5.1 and PowerShell 7.
#
#   powershell -ExecutionPolicy Bypass -File install.ps1 [-Plan -Json] [-Yes] [-NoHarness] [-Postgres embedded] [-Source <zip>]
#   irm <this file's raw URL at tag v<version>> | iex                                             (a person, no flags)
#   & ([scriptblock]::Create((irm <that URL>))) -Plan -Json                                         (flags, no file)
#
#   -Plan -Json  change nothing, download nothing: print the bootstrap (uv, Python 3.13, the code, free space) as one
#                JSON object; the full plan (folders, harness configs, the model) is printed after the bootstrap
#   -Yes         answer every question with its default; with no console and no -Yes the plan is printed, then exit 2
#   -NoHarness   do not register the launcher in any coding harness (later: slopymem register <harness>)
#   -Postgres    system or embedded; default: the system one when it can provision, else embedded
#   -Source      a release archive (path or URL); default: the GitHub tag archive of this script's version
#   --plan --json --yes --no-harness --postgres=X --source=X are accepted too, the words install.sh takes.
#
# -ExecutionPolicy Bypass is for that one process: the machine's policy is never changed. Exit status: 0 done or plan
# printed, 2 stopped at the plan for want of -Yes, 1 failed (one line names the step and the command to see more).
# Everything lands under $env:SLOPYMEM_HOME (default %USERPROFILE%\.slopymemory): the code, the venv, the stores.
[CmdletBinding(PositionalBinding = $false)]       # no positional values: install.sh's words land in $Rest, never in -Postgres
param([switch]$Plan, [switch]$Json, [switch]$Yes, [switch]$NoHarness, [string]$Postgres = '', [string]$Source = '',
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @())
$Version = '0.7.0'
$Repo = 'https://github.com/sebbeklaren/slopymemory'
$RawUrl = ($Repo -replace '^https://github.com/', 'https://raw.githubusercontent.com/') + "/v$Version/install.ps1"
$ScriptFile = $MyInvocation.MyCommand.Path          # $null when run as a script block (irm | iex)
$Utf8 = New-Object System.Text.UTF8Encoding $false

function Quote-Arg([string]$s) {                    # one argument for CreateProcess (the CommandLineToArgvW rules)
    if ($s.Length -gt 0 -and $s -notmatch '[\s"]') { return $s }
    $o = ''; $bs = 0
    foreach ($c in $s.ToCharArray()) {
        if ($c -eq '\') { $bs++; continue }
        if ($c -eq '"') { $o += ('\' * (2 * $bs + 1)) + '"' } else { $o += ('\' * $bs) + $c }
        $bs = 0
    }
    '"' + $o + ('\' * (2 * $bs)) + '"'
}

# Every program is started here: arguments quoted one by one (empty ones kept, which 5.1's & drops), stdin and
# stderr inherited (a question is seen and answered), stdout inherited or read as UTF-8; the exit code returned.
function Invoke-Native([string]$Exe, $ArgList, [switch]$Capture, [switch]$Quiet, [string]$Dir = '', [hashtable]$Env = @{}) {
    $si = New-Object System.Diagnostics.ProcessStartInfo
    $si.FileName = $Exe
    $si.Arguments = (@($ArgList | Where-Object { $null -ne $_ }) | ForEach-Object { Quote-Arg $_ }) -join ' '
    $si.UseShellExecute = $false
    foreach ($k in $Env.Keys) { $si.EnvironmentVariables[$k] = $Env[$k] }
    if ($Dir) { $si.WorkingDirectory = $Dir }
    if ($Capture) { $si.RedirectStandardOutput = $true; $si.StandardOutputEncoding = $Utf8 }
    if ($Quiet) { $si.RedirectStandardError = $true }
    $p = [System.Diagnostics.Process]::Start($si)
    if ($Quiet) { $err = $p.StandardError.ReadToEndAsync() }
    $out = if ($Capture) { $p.StandardOutput.ReadToEnd() } else { '' }
    $p.WaitForExit()
    if ($Quiet) { [void]$err.Result }
    New-Object PSObject -Property @{ Code = $p.ExitCode; Out = $out }
}

function Stop-Step([string]$What, [string]$More) { throw "install.ps1 stopped at $script:Step`: $What; to see more: $More" }

function Remove-Tree([string]$Path) {
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Recurse -Force }
}

function Find-Python313 {                           # what `uv python find --system 3.13` finds, read-only, without uv
    foreach ($n in 'python3.13', 'python3', 'python') {
        foreach ($c in @(Get-Command $n -CommandType Application -ErrorAction SilentlyContinue)) {
            if ($c.Path -like '*\WindowsApps\*') { continue }       # the Store's stand-in, not a Python
            $r = Invoke-Native $c.Path @('-I', '-S', '-B', '-c', 'import sys; print(*sys.version_info[:2])') -Capture -Quiet
            if ($r.Code -eq 0 -and $r.Out.Trim() -eq '3 13') { return $c.Path }
        }
    }
    $d = Get-UvPythonDir
    if (Test-Path -LiteralPath $d) {
        $m = @(Get-ChildItem -LiteralPath $d -Directory | Where-Object { $_.Name -like 'cpython-3.13*' })
        if ($m.Count) { return $m[0].FullName }
    }
    foreach ($root in 'HKCU:\Software\Python\PythonCore', 'HKLM:\Software\Python\PythonCore') {   # PEP 514, as uv reads it
        foreach ($k in @(Get-ChildItem -LiteralPath $root -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -like '3.13*' })) {
            $ip = Get-ItemProperty -LiteralPath (Join-Path $k.PSPath 'InstallPath') -ErrorAction SilentlyContinue
            $exe = if ($ip.ExecutablePath) { $ip.ExecutablePath } elseif ($ip.'(default)') { Join-Path $ip.'(default)' 'python.exe' }
            if ($exe -and (Test-Path -LiteralPath $exe)) { return $exe }
        }
    }
    $null
}

function Get-UvPythonDir {
    if ($env:UV_PYTHON_INSTALL_DIR) { return $env:UV_PYTHON_INSTALL_DIR }
    $uv = Join-Path $env:APPDATA 'uv'
    if (Test-Path -LiteralPath (Join-Path $uv 'data')) { $uv = Join-Path $uv 'data' }
    Join-Path $uv 'python'
}

function Get-UvBin {                                # where uv's installer puts uv.exe
    if ($env:UV_INSTALL_DIR) { return $env:UV_INSTALL_DIR }
    if ($env:XDG_BIN_HOME) { return $env:XDG_BIN_HOME }
    Join-Path $env:USERPROFILE '.local\bin'
}

function Test-CommandOnPath([string]$UserPath) {   # does `slopymem`, on the user's own PATH, find the shim?
    $bin = if ($env:XDG_BIN_HOME) { $env:XDG_BIN_HOME } else { Join-Path $env:USERPROFILE '.local\bin' }
    $was = $env:PATH; $env:PATH = $UserPath          # not this script's PATH, which has uv's folder: often the same one
    try { $on = @(Get-Command slopymem -CommandType Application -ErrorAction SilentlyContinue) } finally { $env:PATH = $was }
    [bool]($on.Count -and [IO.Path]::GetFullPath($on[0].Path) -eq [IO.Path]::GetFullPath((Join-Path $bin 'slopymem.cmd')))
}

function Get-Bootstrap([string]$HomeDir, [string]$From) {
    $blockers = @()
    $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    if ($arch -ne 'AMD64') { $blockers += "Windows on $arch is not supported: slopymemory installs on x64 Windows only" }
    $uv = @(Get-Command uv -CommandType Application -ErrorAction SilentlyContinue)
    $uvPart = if ($uv.Count) { [ordered]@{ found = $true; path = $uv[0].Path } } else {
        [ordered]@{ found = $false; download = 'the official installer from astral.sh; your PATH is left as it is'; lands = (Get-UvBin) } }
    $py = Find-Python313
    $pyPart = if ($py) { [ordered]@{ found = $true; path = $py } } else {
        [ordered]@{ found = $false; download = 'Python 3.13 through uv (about 30 MB), no registry entry'; lands = (Get-UvPythonDir) } }
    $probe = $HomeDir
    while ($probe -and -not (Test-Path -LiteralPath $probe)) { $probe = Split-Path -Parent $probe }
    $free = $null
    try { $free = (New-Object System.IO.DriveInfo ([System.IO.Path]::GetPathRoot($probe))).AvailableFreeSpace } catch { }
    if ($null -ne $free -and $free -lt 4GB) { $blockers += ('only {0:N1} GB free where the install goes; it wants 4 GB' -f ($free / 1GB)) }
    $notes = @()
    if ($HomeDir -match '[^\x00-\x7F]') { $notes += 'home path is not ASCII: Postgres is run from its short path, checked at install' }
    [ordered]@{ uv = $uvPart; python = $pyPart; source = [ordered]@{ from = $From; lands = (Join-Path $HomeDir 'src') }
        home = $HomeDir; free_bytes = $free; free_bytes_needed = 4GB; notes = @($notes); blockers = @($blockers) }
}

function Show-Bootstrap($b) {
    Write-Host "slopymemory $Version for Windows: the bootstrap (nothing is downloaded or written until you say yes)"
    if ($b.uv.found) { Write-Host "  uv: found, $($b.uv.path)" } else { Write-Host "  uv: not found; $($b.uv.download), into $($b.uv.lands)" }
    if ($b.python.found) { Write-Host "  Python 3.13: found, $($b.python.path)" } else { Write-Host "  Python 3.13: not found; $($b.python.download), into $($b.python.lands)" }
    Write-Host "  the code: $($b.source.from) -> $($b.source.lands)"
    if ($null -ne $b.free_bytes) { Write-Host ('  free space: {0:N1} GB where the install goes (4 GB needed)' -f ($b.free_bytes / 1GB)) }
    Write-Host '  then: the full plan (folders, harness configs, the packages, the model) is printed after the bootstrap'
    foreach ($x in $b.notes) { Write-Host "  note: $x" }
    foreach ($x in $b.blockers) { Write-Host "  blocker: $x" }
}

function Get-Rerun($o) {
    $f = '-Yes'
    if ($o.NoHarness) { $f += ' -NoHarness' }
    if ($o.Postgres) { $f += " -Postgres $($o.Postgres)" }
    if ($o.Source) { $f += " -Source `"$($o.Source)`"" }
    if ($ScriptFile) {
        $exe = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh' } else { 'powershell' }
        return "$exe -ExecutionPolicy Bypass -File `"$ScriptFile`" $f"
    }
    "& ([scriptblock]::Create((irm $RawUrl))) $f"
}

function Invoke-SlopymemInstall($o) {
    $ErrorActionPreference = 'Stop'
    $script:Step = 'the flags'; $script:More = 'the first lines of install.ps1 (its flags)'
    $zip = $null
    $keep = @{}
    foreach ($n in 'PATH', 'UV_PROJECT_ENVIRONMENT') { $keep[$n] = [Environment]::GetEnvironmentVariable($n, 'Process') }
    # The console's code page is left as it is: a console switched to UTF-8 is inherited by Postgres' initdb, which
    # then refuses the ANSI-coded data directory path of a home with a non-ASCII letter (measured on CI).
    try {
        if ($o.Postgres -notin '', 'system', 'embedded') { Write-Host "-Postgres takes system or embedded, not '$($o.Postgres)'"; return 1 }
        if ($o.Json -and -not $o.Plan) { Write-Host '-Json goes with -Plan'; return 1 }
        $homeDir = if ($env:SLOPYMEM_HOME) { $env:SLOPYMEM_HOME } else { Join-Path $env:USERPROFILE '.slopymemory' }
        $venv = Join-Path $homeDir 'venv'; $src = Join-Path $homeDir 'src'
        $from = if ($o.Source) { $o.Source } else { "$Repo/archive/refs/tags/v$Version.zip" }
        $script:Step = 'the plan'; $script:More = "Get-ChildItem -LiteralPath `"$homeDir`""
        $b = Get-Bootstrap $homeDir $from
        if ($o.Plan) {
            if ($o.Json) {                      # ASCII, a letter past it as \uXXXX: right in any code page
                $j = ConvertTo-Json -Compress -Depth 5 ([ordered]@{ schema = 1; bootstrap = $b; then = 'the full plan after the bootstrap' })
                Write-Host ([regex]::Replace($j, '[^\x00-\x7F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value }))
            }
            else { Show-Bootstrap $b }
            return 0
        }
        Show-Bootstrap $b
        if ($b.blockers.Count) { Write-Host 'install.ps1 stopped at the plan: a blocker above; nothing was installed'; return 1 }
        $console = -not [Console]::IsInputRedirected -and -not ([Environment]::GetCommandLineArgs() -match '^-noni')
        $yesArg = $null
        if ($o.Yes) { $yesArg = '--yes' } elseif (-not $console) {
            Write-Host 'no console to ask on: re-run with -Yes to install:'; Write-Host "  $(Get-Rerun $o)"; return 2
        } elseif ((Read-Host 'continue? [y/N]') -notmatch '^[yY]') { Write-Host 'stopped: nothing was installed'; return 1 }

        $script:Step = '1/7 uv + Python 3.13'; Write-Host "`n== $script:Step"; $script:More = 'uv --version'
        # Every download below (uv's installer, the release archive) over TLS 1.2: 5.1 may default to older ones
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        if ($b.uv.found) { $uvExe = $b.uv.path; Write-Host "uv found: $uvExe" } else {
            Write-Host 'uv not found; installing it with the official installer from astral.sh (your PATH is left as it is)'
            $ps = [System.Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
            $get = '[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; irm https://astral.sh/uv/install.ps1 | iex'
            $r = Invoke-Native $ps @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $get) -Env @{ UV_NO_MODIFY_PATH = '1' }
            if ($r.Code) { Stop-Step "the uv installer failed (exit $($r.Code))" 'its message above; https://docs.astral.sh/uv/' }
            $uvExe = Join-Path $b.uv.lands 'uv.exe'
            if (-not (Test-Path -LiteralPath $uvExe)) { Stop-Step "uv is not at $uvExe after its installer ran" "Get-ChildItem -LiteralPath `"$($b.uv.lands)`"" }
            # this process's PATH only (its children inherit it; put back at the end): the full plan and the
            # preflight look uv up on PATH. The user's and the machine's PATH are never touched.
            $env:PATH = "$($b.uv.lands);$env:PATH"
        }
        $script:More = "$uvExe python find --system 3.13"
        $find = { $r = Invoke-Native $uvExe @('python', 'find', '--system', '3.13') -Capture -Quiet; if ($r.Code -eq 0) { $r.Out.Trim() } }
        $py = & $find
        if (-not $py) {
            Write-Host 'Python 3.13 not found; uv downloads one (about 30 MB, no admin, no registry entry, no python3.13 link)'
            # flags, not environment variables: a uv too old to know them fails here instead of writing them anyway
            $r = Invoke-Native $uvExe @('python', 'install', '3.13', '--no-registry', '--no-bin')
            if ($r.Code) { Stop-Step "uv python install 3.13 --no-registry --no-bin failed (exit $($r.Code)); it needs uv 0.8 or newer (uv self update)" "$uvExe --version" }
            $py = & $find
            if (-not $py) { Stop-Step 'Python 3.13 was installed but uv does not find it' "$uvExe python find --system 3.13" }
        }
        Write-Host "Python 3.13: $py"

        $script:Step = '2/7 the code'; Write-Host "`n== $script:Step ($from -> $src)"; $script:More = "Get-ChildItem -LiteralPath `"$homeDir`""
        [void][System.IO.Directory]::CreateDirectory($homeDir)
        $zip = Join-Path $homeDir 'src.new.zip'; $unpack = Join-Path $homeDir 'src.unpack'; $new = "$src.new"; $old = "$src.old"
        if (-not (Test-Path -LiteralPath $src) -and (Test-Path -LiteralPath $old)) { Move-Item -LiteralPath $old -Destination $src }   # an earlier swap stopped halfway
        foreach ($d in $unpack, $new, $old) { Remove-Tree $d }
        if ($from -match '^https?://') {
            $ProgressPreference = 'SilentlyContinue'    # 5.1's progress bar slows the download many times over
            try { Invoke-WebRequest -UseBasicParsing -Uri $from -OutFile $zip } catch { Stop-Step "the download of $from failed: $($_.Exception.Message)" "Invoke-WebRequest -Uri $from" }
        } else {
            Copy-Item -LiteralPath $from -Destination $zip -Force
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, $unpack)
        Remove-Item -LiteralPath $zip -Force
        $top = @(Get-ChildItem -LiteralPath $unpack -Force)            # GitHub's archive holds one folder, slopymemory-<version>
        $tree = if ($top.Count -eq 1 -and $top[0].PSIsContainer) { $top[0].FullName } else { $unpack }
        if (-not (Test-Path -LiteralPath (Join-Path $tree 'pyproject.toml'))) { Stop-Step "$from holds no pyproject.toml: not a slopymemory release archive" "the archive itself: $from" }
        Move-Item -LiteralPath $tree -Destination $new
        Remove-Tree $unpack
        if (Test-Path -LiteralPath $src) { Move-Item -LiteralPath $src -Destination $old }      # the old code stays until the new is in place
        try { Move-Item -LiteralPath $new -Destination $src } catch { if (Test-Path -LiteralPath $old) { Move-Item -LiteralPath $old -Destination $src }; throw }
        try { Remove-Tree $old } catch { Write-Host "note: the old code at $old could not be removed ($($_.Exception.Message)); the next run removes it" }
        Write-Host "the code is in $src"

        $script:Step = '3/7 the package'; Write-Host "`n== $script:Step (venv at $venv)"; $script:More = "Get-ChildItem -LiteralPath `"$venv`""
        $lead = "import sys; sys.path.insert(0, sys.argv.pop(1) + '/src'); "
        $r = Invoke-Native $py @('-B', '-c', ($lead + "from slopymemory.install_plan import main; sys.exit(main([a if a != '-' else '' for a in sys.argv[1:]]))"),
            $src, $venv, $homeDir, $(if ($o.NoHarness) { '0' } else { '1' }), $(if ($o.Postgres) { $o.Postgres } else { '-' }), 'no', 'no') -Capture -Dir $src
        Write-Host "the full plan: $($r.Out.Trim())"
        if ($r.Code) { Stop-Step "the full plan could not be made (exit $($r.Code))" 'its blockers above' }
        $full = $r.Out | ConvertFrom-Json
        if (@($full.blockers).Count) { Stop-Step "the full plan has blockers: $(@($full.blockers) -join '; ')" 'the plan above' }
        $r = Invoke-Native $py @('-B', '-c', ($lead + "from slopymemory.install_steps import preflight; sys.exit(preflight(sys.argv[1], yes=sys.argv[2] == '1'))"),
            $src, $venv, $(if ($o.Yes) { '1' } else { '0' })) -Dir $src
        if ($r.Code) { Stop-Step 'the preflight stopped the install (its reason above)' 'the lines above' }
        $env:UV_PROJECT_ENVIRONMENT = $venv
        $r = Invoke-Native $uvExe @('sync', '--frozen', '--no-dev', '--no-editable', '--reinstall-package', 'slopymemory', '--python', $py) -Dir $src
        if ($r.Code) { Stop-Step "uv sync failed (exit $($r.Code)); re-run to resume" 'its message above; SETUP.md#package' }
        $vpy = Join-Path $venv 'Scripts\python.exe'; $sm = Join-Path $venv 'Scripts\slopymem.exe'
        $r = Invoke-Native $vpy @('-c', "import slopymemory, agent_memory; print('package ok')")
        if ($r.Code) { Stop-Step "the package does not import from $venv" "$vpy -c `"import slopymemory`"" }
        $flags = @(); if ($o.NoHarness) { $flags += '--no-harness' }; if ($o.Postgres) { $flags += "--postgres=$($o.Postgres)" }
        $r = Invoke-Native $sm @('record-install', '--source', $src, "--flags=$($flags -join ' ')", '--update-check', 'no', '--auto-update', 'no')
        if ($r.Code) { Stop-Step 'could not write the install record' "$sm doctor" }

        $script:Step = '4/7 Postgres'; Write-Host "`n== $script:Step"; $script:More = "`"$sm`" doctor"
        $pgArgs = @('install-postgres'); if ($o.Postgres) { $pgArgs += '--postgres', $o.Postgres }
        $r = Invoke-Native $sm ($pgArgs + $yesArg)
        if ($r.Code) { Stop-Step "slopymem install-postgres failed (exit $($r.Code))" "$sm doctor" }

        $script:Step = '5/7 the embedder model'; Write-Host "`n== $script:Step (once, about 0.5 GB, into the shared Hugging Face cache)"
        $r = Invoke-Native $sm @('install-model', $yesArg)
        if ($r.Code) { Stop-Step "slopymem install-model failed (exit $($r.Code))" "$sm install-model" }

        $script:Step = '6/7 harnesses and the command'; Write-Host "`n== $script:Step"
        if ($o.NoHarness) { Write-Host 'skipped (-NoHarness); register later: slopymem register <harness>' } else {
            $r = Invoke-Native $sm @('register', '--detected', '--no-summary', $yesArg)
            if ($r.Code) { Stop-Step "slopymem register failed (exit $($r.Code))" "$sm doctor" }
        }
        $r = Invoke-Native $sm @('link-command', '--installer', $yesArg) -Env @{ PATH = $keep.PATH }   # your PATH, not this script's; never a failure
        if ($r.Code) { Write-Host "slopymem was not linked (see above); the command is $sm" }

        $script:Step = '7/7 doctor'; Write-Host "`n== $script:Step"
        $r = Invoke-Native $sm @('doctor') -Capture -Env @{ PYTHONIOENCODING = 'utf-8' }   # read as UTF-8
        $lines = @($r.Out -split "`r?`n" | Where-Object { $_ -ne '' })
        $lines | ForEach-Object { Write-Host $_ }
        if (-not ($lines -match '^doctor:')) { Stop-Step 'the doctor did not run to its verdict line' "$sm doctor" }
        [void](Invoke-Native $sm @('summary'))
        $fails = @($lines | Where-Object { $_ -match '^FAIL\s' } | ForEach-Object { ($_ -split '\s+')[1] })
        if (Test-CommandOnPath $keep.PATH) { Write-Host 'The command is slopymem.' } else { Write-Host "The command is $sm" }
        if ($fails.Count -eq 0) { Write-Host "`nDone. Open any project and ask your agent to set up memory."; return 0 }
        if ($o.NoHarness -and ($fails -join ' ') -eq 'harnesses') {
            Write-Host "`nInstalled. The one FAIL above is expected with -NoHarness (the launcher is registered nowhere yet):"
            Write-Host 'slopymem register <harness> when you want it, then open any project and ask your agent to set up memory.'
            return 0
        }
        Stop-Step "the doctor found $($fails.Count) problem(s): $($fails -join ', ')" "$sm doctor"
    } catch {
        $m = $_.Exception.Message
        if ($m -like 'install.ps1 stopped at *') { Write-Host $m } else { Write-Host "install.ps1 stopped at $script:Step`: $m; to see more: $script:More" }
        return 1
    } finally {
        if ($zip) { foreach ($d in $zip, $unpack, $new) { try { Remove-Tree $d } catch { } } }    # a step 2 cut short leaves no half-made folder
        foreach ($n in $keep.Keys) { [Environment]::SetEnvironmentVariable($n, $keep[$n], 'Process') }
    }
}

$opts = @{ Plan = [bool]$Plan; Json = [bool]$Json; Yes = [bool]$Yes; NoHarness = [bool]$NoHarness; Postgres = $Postgres; Source = $Source }
$bad = $null
$Rest = @($Rest | Where-Object { $null -ne $_ })
for ($i = 0; $i -lt $Rest.Count; $i++) {           # install.sh's spellings, so an agent can use the same words on both
    $a = [string]$Rest[$i]
    switch -Regex ($a) {
        '^--plan$' { $opts.Plan = $true } '^--json$' { $opts.Json = $true } '^--yes$' { $opts.Yes = $true }
        '^--no-harness$' { $opts.NoHarness = $true }
        '^--(postgres|source)=(.*)$' {
            # pwsh -File reads `--source=C:\x` as `-name:value` and hands over `--source=C` and `\x`, the colon dropped
            $k = (Get-Culture).TextInfo.ToTitleCase($Matches[1]); $v = $Matches[2]     # before -match below resets $Matches
            if ($v -notmatch ':' -and $i + 1 -lt $Rest.Count -and [string]$Rest[$i + 1] -match '^[\\/]') { $i++; $v += ':' + [string]$Rest[$i] }
            $opts[$k] = $v
        }
        '^--(postgres|source)$' { $i++; $opts[(Get-Culture).TextInfo.ToTitleCase($Matches[1])] = [string]$Rest[$i] }
        default { $bad = $a }
    }
}
if ($bad) { Write-Host "unknown flag $bad (the flags are in this file's first lines)"; $rc = 1 } else { $rc = Invoke-SlopymemInstall $opts }
$rc = @($rc)[-1]
if ($ScriptFile) { exit $rc } else { $global:LASTEXITCODE = $rc }
