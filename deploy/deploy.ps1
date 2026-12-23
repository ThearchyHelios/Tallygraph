#Requires -Version 5.1
# Offline Windows Docker Desktop deployment. The app and checkpoints both use PostgreSQL.
[CmdletBinding()]
param(
    [Parameter(Position=0)][ValidateSet('CheckPackage','Install','Migrate','Check','Start','Stop','Restart','Rollback','Backup','VerifyBackup','Restore')]
    [string]$Action = 'CheckPackage',
    [ValidatePattern('^[a-z][a-z0-9-]{1,38}$')][string]$Instance = 'agentlab-pg',
    [ValidateRange(1024,65535)][int]$Port = 18080,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$FromContainer,
    [string]$EnvFile,
    [string]$BackupDir,
    [switch]$LeaveStopped
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$Image = 'agentlab:__AGENTLAB_VERSION__'
$PgImage = '__AGENTLAB_PG_IMAGE__'
$Platform = 'linux/__AGENTLAB_ARCH__'
$Db = "$Instance-db"
$Network = "$Instance-net"
$Data = "$Instance-data"
$PgData = "$Instance-pgdata"
$Auth = "$Instance-pgaccess"
$Volumes = @($Data, $PgData, $Auth)
$DbEnv = @('-e', "AGENTLAB_DATABASE_URL=postgresql+asyncpg://agentlab@${Db}:5432/agentlab",
    '-e','AGENTLAB_REQUIRE_POSTGRES=1', '-e','PGPASSFILE=/run/agentlab-db/.postgres/pgpass',
    '-v',"${Auth}:/run/agentlab-db:ro")
$Run = @('run','--pull','never','--platform',$Platform)
$Once = $Run + @('--rm')
$Config = @()
$EnvHash = 'none'
$Public = '^AGENTLAB_(AUTH_MODE|SCHEDULER|MONITORING_CASES|CASE_RETRIEVAL|SANDBOX_BACKEND|WORKERS|DB_(STARTUP_TIMEOUT|POOL_SIZE|MAX_OVERFLOW|POOL_TIMEOUT|POOL_RECYCLE))=[A-Za-z0-9_-]+$'
$Carry = @()
$OldId = 'none'
$OldPolicy = 'no'
$OldSource = ''
$Deployment = [guid]::NewGuid().ToString('N')
$Label = "agentlab.pg.site=$Deployment"

function Invoke-Engine([string[]]$Argv) {
    $result = & docker @Argv
    if ($LASTEXITCODE -ne 0) {
        # Only display the short error codes returned by our JSON helpers.
        if (($result -join '') -match '"(error|stage)"\s*:\s*"([a-z_]{1,48})"') {
            throw "AgentLab failed at $($Matches[2]). No source data was replaced."
        }
        throw "Docker $($Argv[0]) failed. Check Docker Desktop and the message above."
    }
    return $result
}

function Get-ContainerInfo([string]$Name) {
    $raw = Invoke-Engine @('container','inspect',$Name)
    return (($raw -join "`n") | ConvertFrom-Json)[0]
}

function Confirm-Package {
    $lines = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'SHA256SUMS')
    foreach ($name in @('image.tar','postgres-image.tar','deploy.ps1')) {
        $item = @($lines | Where-Object { $_ -match ('^[a-fA-F0-9]{64} [ *]' + [regex]::Escape($name) + '$') })
        $path = Join-Path $PSScriptRoot $name
        if ($item.Length -ne 1 -or (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $item[0].Substring(0,64)) {
            throw "Package verification failed for $name. Use the complete offline package."
        }
    }
    Write-Host "Package checked. $Image, $PgImage, $Platform"
}

function Import-Images {
    Confirm-Package
    foreach ($file in @('image.tar','postgres-image.tar')) {
        Invoke-Engine @('load','-i',(Join-Path $PSScriptRoot $file)) | Out-Null
    }
    foreach ($tag in @($Image,$PgImage)) {
        $arch = Invoke-Engine @('image','inspect','--format','{{.Os}}/{{.Architecture}}',$tag)
        if ($arch -ne $Platform) { throw "Expected $Platform for $tag. Found $arch." }
    }
}

function Wait-Database {
    for ($i=0; $i -lt 90; $i++) {
        & docker exec $Db pg_isready -q -h 127.0.0.1 -U agentlab -d agentlab
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Seconds 2
    }
    throw "PostgreSQL did not start. Check docker logs $Db."
}

function Confirm-Ready {
    for ($i=0; $i -lt 120; $i++) {
        $container = Get-ContainerInfo $Instance
        if (-not $container.State.Running) { throw "App stopped. Check docker logs $Instance." }
        if ($container.State.Health.Status -eq 'healthy') {
            $check = Invoke-Engine @('exec',$Instance,'python','-m','app.db.check_postgres') | ConvertFrom-Json
            if (-not $check.ok -or $check.application -ne 'postgresql' -or $check.checkpoints -ne 'postgresql') {
                throw 'PostgreSQL read/write check failed.'
            }
            $published = $container.NetworkSettings.Ports.'8000/tcp'[0].HostPort
            Write-Host "PostgreSQL verified for application and checkpoints. http://127.0.0.1:$published/modeling"
            return
        }
        Start-Sleep -Seconds 2
    }
    throw "Service did not become healthy. Check docker logs $Instance."
}

function Confirm-Owned {
    $app = Get-ContainerInfo $Instance
    $owner = $app.Config.Labels.'agentlab.pg.site'
    if ($owner -notmatch '^[0-9a-f]{32}$' -or $app.Config.Labels.'agentlab.pg.role' -ne 'app') {
        throw 'This is not a managed PostgreSQL deployment.'
    }
    $dbInfo = Get-ContainerInfo $Db
    if ($dbInfo.Config.Labels.'agentlab.pg.site' -ne $owner -or $dbInfo.Config.Labels.'agentlab.pg.role' -ne 'db') {
        throw 'Database container belongs to another deployment.'
    }
    foreach ($v in $Volumes) {
        $meta = (Invoke-Engine @('volume','inspect',$v) | Out-String | ConvertFrom-Json)[0]
        if ($meta.Labels.'agentlab.pg.site' -ne $owner) { throw "Wrong volume $v." }
    }
    $script:OldId = $app.Config.Labels.'agentlab.pg.previous'
    $script:OldPolicy = $app.Config.Labels.'agentlab.pg.previous-policy'
}

function Confirm-NoPrevious {
    if ($OldId -ne 'none' -and (Invoke-Engine @('ps','-q','--no-trunc','--filter',"id=$OldId"))) {
        throw 'Previous SQLite service is running. Do not run both copies.'
    }
}

function Start-Site {
    Confirm-NoPrevious
    Invoke-Engine @('start',$Db) | Out-Null
    Wait-Database
    Invoke-Engine @('start',$Instance) | Out-Null
    Confirm-Ready
}

function Confirm-ExclusiveSource {
    foreach ($id in (Invoke-Engine @('ps','-q','--no-trunc'))) {
        if ($id -eq $OldId) { continue }
        $mounts = Invoke-Engine @('inspect','--format','{{json .Mounts}}',$id) | ConvertFrom-Json
        foreach ($mount in $mounts) {
            if ($mount.RW -and ($mount.Source -eq $OldSource -or
                $mount.Source.StartsWith("$OldSource/") -or $OldSource.StartsWith("$($mount.Source)/"))) {
                throw 'Another running container can write the original data directory. Stop that writer first.'
            }
        }
    }
}

function Stop-Site {
    Invoke-Engine @('stop','-t','90',$Instance) | Out-Null
    Invoke-Engine @('stop','-t','90',$Db) | Out-Null
}

function Read-Settings {
    $specified = @{}
    if ($EnvFile) {
        $path = (Resolve-Path -LiteralPath $EnvFile).ProviderPath
        foreach ($line in (Get-Content -LiteralPath $path -Encoding UTF8)) {
            if ($line -match '^\s*(#|$)') { continue }
            if ($line -cnotmatch '^(AGENTLAB_[A-Z0-9_]+)=(.*)$') { throw 'Use AGENTLAB_NAME=value in the runtime file.' }
            $key = $Matches[1]
            if ($key -match '^AGENTLAB_(DATABASE_.*|DB_PGBOUNCER|CHECKPOINT_URL|DATA_DIR|REQUIRE_POSTGRES|WEB_DIST|BUILD|PORT|HOST)$' -or $specified.ContainsKey($key)) {
                throw "Reserved or duplicate setting $key."
            }
            $specified[$key] = $Matches[2]
        }
        $script:Config += @('--env-file',$path)
        $script:EnvHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash
    }
    if ($Action -ne 'Migrate') { return }
    if (-not $FromContainer) { throw 'Migrate needs -FromContainer with the old AgentLab container name.' }
    $old = Get-ContainerInfo $FromContainer
    if ($old.Config.Labels.'org.opencontainers.image.title' -ne 'AgentLab' -or $old.HostConfig.AutoRemove) {
        throw 'Expected a persistent AgentLab container. Avoid stopping an auto-remove container.'
    }
    if ($old.Mounts.Count -ne 1 -or $old.Mounts[0].Destination -ne '/data' -or
        $old.Mounts[0].Type -notin @('bind','volume')) {
        throw 'Expected one /data mount (named/anonymous volume or Windows folder). Review custom mounts separately.'
    }
    $script:OldId = $old.Id
    $script:OldSource = $old.Mounts[0].Source
    $script:OldPolicy = $old.HostConfig.RestartPolicy.Name
    $externalKey = $false
    # Preserve public operating flags. Secrets are never copied to command-line arguments.
    foreach ($entry in $old.Config.Env) {
        $key,$value = $entry -split '=',2
        if (-not $value -or $key -notlike 'AGENTLAB_*') { continue }
        if ($key -match '^AGENTLAB_(DATABASE_URL|CHECKPOINT_URL|DATABASE_DIRECT_URL)$') { throw 'Only SQLite sources can be migrated.' }
        if ($key -eq 'AGENTLAB_DATA_DIR' -and $value -ne '/data') { throw 'Custom data path requires a separate migration.' }
        if ($key -eq 'AGENTLAB_SECRET_KEY') { $externalKey = $true }
        if ($key -in @('AGENTLAB_SECRET_KEY','AGENTLAB_AUTH_MODE') -and $specified.ContainsKey($key) -and
            $specified[$key] -cne $value) { throw "Use the original value of $key." }
        if ($specified.ContainsKey($key) -or $key -match '^AGENTLAB_(DATA_DIR|WEB_DIST|BUILD|MICROVM_IMAGE|PORT|HOST)$') { continue }
        if ($entry -cmatch $Public) {
            $script:Carry += $entry
            $script:Config += @('-e',$entry)
        } else {
            throw "Provide your original runtime setting $key with -EnvFile. Do not post the value."
        }
    }
    if (-not $externalKey -and $specified['AGENTLAB_SECRET_KEY']) {
        throw 'Keep the key from the original data directory. Remove AGENTLAB_SECRET_KEY from -EnvFile.'
    }
    Confirm-ExclusiveSource
}

function Get-BackupMount([switch]$Create) {
    if (-not $BackupDir) { throw 'Specify -BackupDir with a dedicated local directory.' }
    if ($Create) {
        if (Test-Path -LiteralPath $BackupDir) { throw 'Choose a new backup directory.' }
        $null = New-Item -ItemType Directory -Path $BackupDir
    }
    $path = (Resolve-Path -LiteralPath $BackupDir).ProviderPath
    if ($path.Contains(',') -or -not (Test-Path -LiteralPath $path -PathType Container)) {
        throw 'Choose a directory without commas.'
    }
    $mount = "type=bind,source=$path,target=/backup"
    if (-not $Create) { $mount += ',readonly' }
    return @('--mount',$mount)
}

function Invoke-PgTool([string[]]$MountArgs, [string[]]$ToolArgs) {
    Invoke-Engine ($Once + @('--user','0','--network',$Network,'-v',"${Auth}:/run/agentlab-db:ro",
        '-e','PGPASSFILE=/run/agentlab-db/.postgres/pgpass') + $MountArgs +
        @($PgImage,$ToolArgs[0],'-h',$Db,'-U','agentlab','-d','agentlab','-w') +
        $ToolArgs[1..($ToolArgs.Length-1)]) | Out-Null
}

function Confirm-Backup {
    $mount = Get-BackupMount
    $offline = $Once + @('--user','0','--network','none') + $mount
    Invoke-Engine ($offline + @($Image,'python','-m','app.db.site_bundle','verify')) | Out-Null
    Invoke-Engine ($offline + @($PgImage,'pg_restore','--list','/backup/agentlab.dump')) | Out-Null
    $profile = Get-Content -Raw -LiteralPath (Join-Path $BackupDir 'runtime.json') -Encoding UTF8 | ConvertFrom-Json
    if ($profile.env -notmatch '^(none|[A-Fa-f0-9]{64})$') { throw 'Invalid runtime profile.' }
    foreach ($entry in $profile.flags) {
        if ($entry -cnotmatch $Public) { throw 'Invalid setting in backup.' }
        if ($Action -eq 'Restore') {
            $script:Carry += $entry
            $script:Config += @('-e',$entry)
        }
    }
    if ($Action -eq 'Restore' -and $profile.env -ne $EnvHash) {
        throw 'Use the same -EnvFile as the source deployment, including the original external key.'
    }
    Write-Host 'Verified dump catalog, runtime profile, manifest and file checksums.'
}

function Save-Site {
    $app = Get-ContainerInfo $Instance
    if (-not $app.State.Running) { throw 'Start and check the site before backup.' }
    Confirm-Ready
    $labels = $app.Config.Labels
    $flags = @($labels.'agentlab.pg.flags' -split ',' | Where-Object { $_ })
    $profile = @{env=$labels.'agentlab.pg.envhash'; flags=$flags} | ConvertTo-Json -Compress
    $mount = Get-BackupMount -Create
    [IO.File]::WriteAllText((Convert-Path -LiteralPath $BackupDir) + '/runtime.json',$profile)
    $success = $false
    try {
        Invoke-Engine @('stop','-t','90',$Instance) | Out-Null
        Invoke-PgTool $mount @('pg_dump','-Fc','--no-owner','--file=/backup/agentlab.dump')
        Invoke-Engine ($Once + @('--network','none','--user','0','-v',"${Data}:/data:ro") +
            $mount + @($Image,'python','-m','app.db.site_bundle','pack')) | Out-Null
        Confirm-Backup
        $success = $true
    } finally {
        if ($success -and $LeaveStopped) {
            Invoke-Engine @('stop','-t','90',$Db) | Out-Null
        } else {
            Invoke-Engine @('start',$Instance) | Out-Null
            Confirm-Ready
        }
    }
}

function New-Site {
    Read-Settings
    $containers = @(Invoke-Engine @('container','ls','-a','--format','{{.Names}}'))
    $existing = @(Invoke-Engine @('volume','ls','--format','{{.Name}}'))
    $networks = @(Invoke-Engine @('network','ls','--format','{{.Name}}'))
    if ($containers -contains $Instance -or $containers -contains $Db -or $networks -contains $Network) {
        throw 'Instance name is occupied. Use Check or choose a new -Instance.'
    }
    foreach ($vol in $Volumes) {
        if ($existing -contains $vol) { throw "Existing volume $vol. Choose a new -Instance." }
    }
    Import-Images
    if ($Action -eq 'Restore') { Confirm-Backup }
    if ($Action -eq 'Migrate') {
        Invoke-Engine ($Once + @('--network','none','--user','0','--volumes-from',"${OldId}:ro") +
            $Config + @($Image,'python','-m','app.db.site_storage','preflight','--host',$Db)) | Out-Null
    }
    Invoke-Engine @('network','create','--label',$Label,$Network) | Out-Null
    foreach ($vol in $Volumes) {
        Invoke-Engine @('volume','create','--label',$Label,$vol) | Out-Null
        $meta = (Invoke-Engine @('volume','inspect',$vol) | Out-String | ConvertFrom-Json)[0]
        if ($meta.Labels.'agentlab.pg.site' -ne $Deployment) { throw "Volume $vol already in use." }
    }
    $restartOld = $false
    $madeDb = $false
    $madeApp = $false
    try {
        Invoke-Engine ($Once + @('--network','none','--user','0','-v',"${Auth}:/run/agentlab-db",
            $Image,'python','-m','app.db.site_storage','credentials','--host',$Db)) | Out-Null
        Invoke-Engine ($Run + @('-d','--name',$Db,'--label',$Label,'--label','agentlab.pg.role=db',
            '--network',$Network,'-v',"${PgData}:/var/lib/postgresql/data",'-v',"${Auth}:/run/agentlab-db:ro",
            '-e','POSTGRES_USER=agentlab','-e','POSTGRES_DB=agentlab',
            '-e','POSTGRES_PASSWORD_FILE=/run/agentlab-db/.postgres/password',$PgImage)) | Out-Null
        $madeDb = $true
        Wait-Database
        $preparation = $Once + @('--user','0','--network',$Network,'-v',"${Data}:/target") + $Config + $DbEnv
        if ($Action -eq 'Migrate') {
            $restartOld = (Get-ContainerInfo $OldId).State.Running
            if ($OldPolicy -eq 'always') { Invoke-Engine @('update','--restart','no',$OldId) | Out-Null }
            if ($restartOld) { Invoke-Engine @('stop','-t','90',$OldId) | Out-Null }
            if ((Get-ContainerInfo $OldId).State.Running) { throw 'Previous service is still active.' }
            Confirm-ExclusiveSource
            $receipt = Invoke-Engine ($preparation + @('--volumes-from',"${OldId}:ro",
                $Image,'python','-m','app.db.site_storage','migrate','--host',$Db)) | ConvertFrom-Json
            if (-not ($receipt.ok -and $receipt.strict) -or $receipt.dry_run -or $receipt.orphans -or
                $receipt.rows -ne $receipt.verified_rows -or $receipt.checkpoints -ne $receipt.verified_checkpoints -or
                $receipt.pending_writes -ne $receipt.verified_pending_writes) { throw 'Migration verification failed.' }
            Write-Host "Verified $($receipt.rows) rows, $($receipt.checkpoints) checkpoints, $($receipt.pending_writes) pending writes."
        } elseif ($Action -eq 'Restore') {
            $backup = Get-BackupMount
            Invoke-Engine ($Once + @('--network','none','--user','0','-v',"${Data}:/data") +
                $backup + @($Image,'python','-m','app.db.site_bundle','unpack')) | Out-Null
            Invoke-PgTool $backup @('pg_restore','--exit-on-error','--single-transaction',
                '--no-owner','--no-privileges','/backup/agentlab.dump')
        } else {
            Invoke-Engine ($preparation + @($Image,'python','-m','app.db.site_storage','install','--host',$Db)) | Out-Null
        }
        $mount = @('-v',"${Data}:/data")
        Invoke-Engine ($Once + $mount + @('--network','none',$Image,'python','-m','app.ops','state',
            '--set','builtin','--container',$Db,'--volume',$PgData,'--network',$Network)) | Out-Null
        Invoke-Engine ($Run + @('-d','--name',$Instance,'--network',$Network,'--label',$Label,
            '--label','agentlab.pg.role=app','--label',"agentlab.pg.previous=$OldId",
            '--label',"agentlab.pg.previous-policy=$OldPolicy",
            '--label',"agentlab.pg.envhash=$EnvHash",'--label',"agentlab.pg.flags=$($Carry -join ',')",
            '-p',"127.0.0.1:${Port}:8000") + $mount + $Config + $DbEnv + @($Image)) | Out-Null
        $madeApp = $true
        Confirm-Ready
        Invoke-Engine @('update','--restart','unless-stopped',$Db,$Instance) | Out-Null
    } catch {
        if ($madeApp) { Invoke-Engine @('stop','-t','90',$Instance) | Out-Null }
        if ($madeDb) { & docker stop -t 90 $Db | Out-Null }
        if ($OldPolicy -eq 'always') { Invoke-Engine @('update','--restart','always',$OldId) | Out-Null }
        if ($restartOld) { Invoke-Engine @('start',$OldId) | Out-Null }
        throw
    }
}

if ($Action -eq 'CheckPackage') { Confirm-Package; return }
if ((Invoke-Engine @('version','--format','{{.Server.Os}}')) -ne 'linux') { throw 'Switch Docker Desktop to Linux containers.' }
switch ($Action) {
    'Install'  { New-Site }
    'Migrate'  { New-Site }
    'Restore'  { New-Site }
    'Backup'   { Confirm-Owned; Save-Site }
    'VerifyBackup' { Import-Images; Confirm-Backup }
    'Check'    { Confirm-Owned; Confirm-Ready }
    'Start'    { Confirm-Owned; Start-Site }
    'Stop'     { Confirm-Owned; Stop-Site }
    'Restart'  { Confirm-Owned; Confirm-NoPrevious; Stop-Site; Start-Site }
    'Rollback' {
        Confirm-Owned
        if ($OldId -eq 'none') { throw 'No prior SQLite container for this site.' }
        $null = Get-ContainerInfo $OldId
        Stop-Site
        if ($OldPolicy -eq 'always') { Invoke-Engine @('update','--restart','always',$OldId) | Out-Null }
        Invoke-Engine @('start',$OldId) | Out-Null
        Write-Host 'Previous SQLite container started. Later PostgreSQL edits remain in the new volumes.'
    }
}
