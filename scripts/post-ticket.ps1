#Requires -Version 5.1
# Post-ticket cleanup: push the finished ticket branch, drop it locally, clear test temp dirs.
# Run from the repo root after the suites have already been verified (this does not run tests):
#   powershell -File scripts\post-ticket.ps1           # push, delete local branch, clean temp
#   powershell -File scripts\post-ticket.ps1 -DryRun   # print the plan, change nothing
#
# The push goes to origin (SSH in this repo). If the push fails the script stops there,
# so the local branch is never deleted unpushed. The next ticket branches from
# origin/<pushed-branch> after this script has switched to main.

param(
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

function Fail([string]$Message) {
    Write-Host "[post-ticket] error: $Message" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath '.git')) {
    Fail 'run this from the repo root (no .git here)'
}

$branch = & git symbolic-ref --short -q HEAD
if ($LASTEXITCODE -ne 0 -or -not $branch) {
    Fail 'not on a branch (detached HEAD?)'
}
if ($branch -notlike 'feat/t*') {
    Fail "current branch '$branch' does not match feat/t*"
}

$dirty = & git status --porcelain
if ($LASTEXITCODE -ne 0) {
    Fail 'git status failed'
}
if ($dirty) {
    Fail ("working tree is dirty - commit or stash first:`n" + ($dirty -join "`n"))
}

if ($DryRun) {
    Write-Host '[post-ticket] dry-run - nothing will be changed'
    Write-Host "[post-ticket] would push '$branch' to origin"
    Write-Host '[post-ticket] would check out main'
    Write-Host "[post-ticket] would delete local branch '$branch'"
    $planDirs = @(Get-ChildItem -LiteralPath $env:TEMP -Directory -Filter 'nexq-*' -ErrorAction SilentlyContinue)
    if ($planDirs.Count -eq 0) {
        Write-Host '[post-ticket] no %TEMP%\nexq-* dirs to remove'
    }
    foreach ($dir in $planDirs) {
        Write-Host "[post-ticket] would remove $($dir.FullName)"
    }
    exit 0
}

Write-Host "[post-ticket] pushing '$branch' to origin"
& git push origin $branch
if ($LASTEXITCODE -ne 0) {
    Fail "push failed - local branch '$branch' left in place"
}

Write-Host '[post-ticket] checking out main'
& git checkout main
if ($LASTEXITCODE -ne 0) {
    Fail "checkout of main failed - local branch '$branch' left in place"
}

# -D not -d: ticket branches are never merged into main, so -d would always refuse.
# The push above already put every commit on origin, which is the safety -d checks for.
Write-Host "[post-ticket] deleting local branch '$branch'"
& git branch -D $branch
if ($LASTEXITCODE -ne 0) {
    Fail "could not delete local branch '$branch'"
}

$tempDirs = @(Get-ChildItem -LiteralPath $env:TEMP -Directory -Filter 'nexq-*' -ErrorAction SilentlyContinue)
if ($tempDirs.Count -eq 0) {
    Write-Host '[post-ticket] no %TEMP%\nexq-* dirs to remove'
}
foreach ($dir in $tempDirs) {
    try {
        Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop
        Write-Host "[post-ticket] removed $($dir.FullName)"
    }
    catch {
        Write-Host "[post-ticket] warning: could not remove $($dir.FullName): $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host "[post-ticket] done - next ticket: git checkout -b <name> origin/$branch"
