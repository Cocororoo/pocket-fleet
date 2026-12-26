<#
.SYNOPSIS
  Windows-native Blender Cycles (OptiX) render pool with a smoke test and a benchmark
  that finds the best number of workers for a scene.

.FEATURES
  - Dynamic placeholder frame claiming (use_placeholder=True, use_overwrite=False)
    for zero tail imbalance and automatic resume after interruption.
  - Strict OPTIX GPU-only rendering + low-overhead PNG compression (default 15%).
  - BelowNormal priority (keeps the desktop responsive) + optional CPU affinity mask.
  - -SmokeTest mode: renders start/mid/end frames and verifies integrity & non-black luminance.
  - -Benchmark mode: empirically measures N=1..4 workers on a short slice, tracks steady-state
    frames/min + GPU power/util + peak VRAM (cap: 85% of the card), and saves render_profile.json.
  - Optional native Windows ffmpeg.exe NVENC muxing (zero WSL/9P overhead).
#>
param(
    [Parameter(Mandatory=$true)][string]$BlendFile,
    [Parameter(Mandatory=$true)][string]$OutDir,
    [Parameter(Mandatory=$true)][int]$StartFrame,
    [Parameter(Mandatory=$true)][int]$EndFrame,
    [string]$BlenderExe = '',
    [string]$FramesDir = '',
    [int]$Workers = 0,
    [int]$ThreadsPerWorker = 0,
    [int]$StaggerMs = 1500,
    [int]$PngCompression = 15,
    [int]$Samples = 0,
    [int]$ResScale = 0,
    [ValidateSet('OPTIX','OPENIMAGEDENOISE','KEEP')][string]$Denoiser = 'OPTIX',
    [switch]$AnimatedSeed,
    [switch]$GpuCompositor,
    [ValidateSet('BelowNormal','Normal')][string]$Priority = 'BelowNormal',
    # Hybrid CPUs: bit mask of the logical processors to use, e.g. 0x0FFF for the first 12. 0 = all.
    [long]$AffinityMask = 0,
    [bool]$CleanStalePlaceholders = $true,
    [switch]$SmokeTest,
    [switch]$Benchmark,
    [int[]]$BenchWorkers = @(1, 2, 3, 4),
    [int]$BenchFrames = 12,
    [int]$VramCapMiB = 0,
    [string]$MuxOutput = '',
    [int]$Fps = 30,
    [string]$AudioFile = '',
    [string]$AudioStart = '',
    [string]$AudioDuration = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$utf8 = [Text.UTF8Encoding]::new($false)

# Auto-discover Blender executable if not explicitly provided
if (-not $BlenderExe) {
    $cmd = Get-Command blender.exe -ErrorAction SilentlyContinue
    if ($cmd) {
        $BlenderExe = $cmd.Source
    } else {
        $cand = Get-ChildItem "$env:ProgramFiles\Blender Foundation\Blender *\blender.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | Select-Object -First 1
        if ($cand) { $BlenderExe = $cand.FullName }
    }
}
if (-not $BlenderExe -or !(Test-Path -LiteralPath $BlenderExe)) {
    throw "Blender executable not found. Pass -BlenderExe explicitly."
}
# Without this Windows moves a windowless Blender to the E-cores after its first frame and the GPU waits (one-time, per exe path)
try { & powercfg.exe /powerthrottling disable /path "$BlenderExe" 2>$null | Out-Null } catch {}
if (!(Test-Path -LiteralPath $BlendFile)) {
    throw "Blend file not found: $BlendFile"
}

# Card limits, used for the VRAM cap and the power percentage
$gpuPowerLimit = 0.0
try {
    $card = ((& nvidia-smi.exe --query-gpu=memory.total,power.limit --format=csv,noheader,nounits 2>$null) | Select-Object -First 1) -split ','
    if ($VramCapMiB -le 0) { $VramCapMiB = [int]([double]$card[0].Trim() * 0.85) }
    $gpuPowerLimit = [double]$card[1].Trim()
} catch {}
if ($VramCapMiB -le 0) { $VramCapMiB = [int]::MaxValue }
$cpuThreads = [Environment]::ProcessorCount
if ($AffinityMask -ne 0) {
    $cpuThreads = ([Convert]::ToString($AffinityMask, 2).ToCharArray() | Where-Object { $_ -eq '1' }).Count
}

$WorkerPy = Join-Path $PSScriptRoot 'render_worker.py'
if (!(Test-Path -LiteralPath $WorkerPy)) {
    throw "render_worker.py not found next to render_pool.ps1 ($WorkerPy)"
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
if (-not $FramesDir) { $FramesDir = Join-Path $OutDir 'frames' }

function Invoke-PoolRun {
    param(
        [string]$RunOutDir,
        [int]$RunStart,
        [int]$RunEnd,
        [int]$RunWorkers,
        [int]$RunThreads,
        [int]$RunStaggerMs,
        [int]$RunPngComp,
        [int]$RunSamples,
        [int]$RunResScale,
        [string]$RunPriority,
        [long]$RunAffinity,
        [bool]$CleanZeroByte
    )
    New-Item -ItemType Directory -Force -Path $RunOutDir | Out-Null
    if ($CleanZeroByte) {
        Get-ChildItem -LiteralPath $RunOutDir -Filter 'frame_*.png' -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Length -eq 0 } | Remove-Item -Force -ErrorAction SilentlyContinue
    }

    $logDir = Join-Path $RunOutDir '_pool_logs'
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $gpuCsv = Join-Path $logDir 'gpu.csv'
    $nvProc = $null
    try {
        $nvProc = Start-Process -FilePath 'nvidia-smi.exe' `
            -ArgumentList '--query-gpu=timestamp,utilization.gpu,power.draw,memory.used','--format=csv,noheader,nounits','-l','1' `
            -PassThru -NoNewWindow -RedirectStandardOutput $gpuCsv -RedirectStandardError (Join-Path $logDir 'gpu.err')
    } catch {}

    $procs = @()
    $t0 = Get-Date
    try {
        for ($i = 0; $i -lt $RunWorkers; $i++) {
            $log = Join-Path $logDir "worker_$i.log"
            $err = Join-Path $logDir "worker_$i.err"
            $argList = @(
                '-b', $BlendFile,
                '-t', "$RunThreads",
                '-P', $WorkerPy,
                '--',
                '--out-dir', $RunOutDir,
                '--start', "$RunStart",
                '--end', "$RunEnd",
                '--png-compression', "$RunPngComp",
                '--worker-id', "$i"
            )
            if ($RunSamples -gt 0) { $argList += @('--samples', "$RunSamples") }
            if ($RunResScale -gt 0) { $argList += @('--res-scale', "$RunResScale") }
            $argList += @('--denoiser', $Denoiser)
            if ($AnimatedSeed) { $argList += '--animated-seed' }
            if ($GpuCompositor) { $argList += '--gpu-compositor' }

            Write-Host "[render_pool] Starting worker $i/$RunWorkers (-t $RunThreads, priority=$RunPriority, affinity=$RunAffinity) on $RunStart..$RunEnd"
            $p = Start-Process -FilePath $BlenderExe -ArgumentList $argList `
                -PassThru -NoNewWindow -RedirectStandardOutput $log -RedirectStandardError $err
            # PowerShell 5.1 quirk: touching .Handle caches the Win32 handle so .ExitCode is populated after WaitForExit()
            $null = $p.Handle
            try {
                $p.PriorityClass = $RunPriority
                if ($RunAffinity -ne 0) { $p.ProcessorAffinity = [IntPtr]$RunAffinity }
            } catch {}
            $procs += $p
            if ($i -lt ($RunWorkers - 1) -and $RunStaggerMs -gt 0) {
                Start-Sleep -Milliseconds $RunStaggerMs
            }
        }
        foreach ($p in $procs) { $p.WaitForExit() }
    } finally {
        if ($nvProc) { try { Stop-Process -Id $nvProc.Id -Force -ErrorAction SilentlyContinue } catch {} }
    }
    $wallSec = ((Get-Date) - $t0).TotalSeconds
    $badExits = @($procs | Where-Object { $_.ExitCode -ne 0 } | ForEach-Object { $_.ExitCode })

    # Collect frame stats & steady-state throughput (skip first $RunWorkers frames to exclude .blend load)
    $rendered = @(Get-ChildItem -LiteralPath $RunOutDir -Filter 'frame_*.png' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Length -gt 0 } | Sort-Object LastWriteTimeUtc)
    $expected = $RunEnd - $RunStart + 1
    $steadyFpm = $null
    $steadySecPerFrame = $null
    if ($rendered.Count -gt ($RunWorkers + 1)) {
        $firstSteady = $rendered[$RunWorkers].LastWriteTimeUtc
        $lastSteady = $rendered[$rendered.Count - 1].LastWriteTimeUtc
        $steadySpan = ($lastSteady - $firstSteady).TotalSeconds
        $steadyCount = $rendered.Count - $RunWorkers - 1
        if ($steadySpan -gt 0.5 -and $steadyCount -gt 0) {
            $steadySecPerFrame = [math]::Round($steadySpan / $steadyCount, 3)
            $steadyFpm = [math]::Round($steadyCount / ($steadySpan / 60.0), 2)
        }
    }

    # Parse GPU CSV
    $utils = @(); $powers = @(); $vrams = @()
    if (Test-Path -LiteralPath $gpuCsv) {
        foreach ($line in (Get-Content -LiteralPath $gpuCsv -ErrorAction SilentlyContinue)) {
            $pts = $line -split ','
            if ($pts.Count -ge 4) {
                try {
                    $utils += [double]$pts[1].Trim()
                    $powers += [double]$pts[2].Trim()
                    $vrams += [double]$pts[3].Trim()
                } catch {}
            }
        }
    }
    $gpuBusyPct = if ($utils.Count -gt 0) { [math]::Round((@($utils | Where-Object { $_ -ge 10 }).Count / $utils.Count) * 100, 1) } else { 0 }
    $gpuUtilAvg = if ($utils.Count -gt 0) { [math]::Round(($utils | Measure-Object -Average).Average, 1) } else { 0 }
    $gpuPowerAvg = if ($powers.Count -gt 0) { [math]::Round(($powers | Measure-Object -Average).Average, 1) } else { 0 }
    $vramPeak = if ($vrams.Count -gt 0) { [math]::Round(($vrams | Measure-Object -Maximum).Maximum, 0) } else { 0 }

    return [ordered]@{
        workers = $RunWorkers
        threads_per_worker = $RunThreads
        affinity_mask = $RunAffinity
        frames_done = $rendered.Count
        frames_expected = $expected
        wall_s = [math]::Round($wallSec, 2)
        wall_sec_per_frame = if ($rendered.Count -gt 0) { [math]::Round($wallSec / $rendered.Count, 3) } else { $null }
        wall_fpm = if ($wallSec -gt 0 -and $rendered.Count -gt 0) { [math]::Round($rendered.Count / ($wallSec / 60.0), 2) } else { 0 }
        steady_sec_per_frame = $steadySecPerFrame
        steady_fpm = $steadyFpm
        gpu_busy_pct = $gpuBusyPct
        gpu_util_avg_pct = $gpuUtilAvg
        gpu_power_avg_w = $gpuPowerAvg
        gpu_power_pct = if ($gpuPowerLimit -gt 0) { [math]::Round(($gpuPowerAvg / $gpuPowerLimit) * 100, 1) } else { $null }
        vram_peak_mib = $vramPeak
        bad_exits = $badExits
        ok = ($badExits.Count -eq 0 -and $rendered.Count -ge $expected)
    }
}

# Mode 1: 3-frame Smoke Test
if ($SmokeTest) {
    $mid = [math]::Floor(($StartFrame + $EndFrame) / 2)
    $smokeFrames = (@($StartFrame, $mid, $EndFrame) | Select-Object -Unique) -join ','
    $smokeDir = Join-Path $OutDir 'smoke_check'
    New-Item -ItemType Directory -Force -Path $smokeDir | Out-Null
    $reportPath = Join-Path $smokeDir 'smoke_report.json'
    $smokeThreads = if ($ThreadsPerWorker -gt 0) { $ThreadsPerWorker } else { $cpuThreads }
    $argList = @(
        '-b', $BlendFile,
        '-t', "$smokeThreads",
        '-P', $WorkerPy,
        '--',
        '--out-dir', $smokeDir,
        '--frames', $smokeFrames,
        '--png-compression', "$PngCompression",
        '--smoke-report', $reportPath
    )
    if ($Samples -gt 0) { $argList += @('--samples', "$Samples") }
    if ($ResScale -gt 0) { $argList += @('--res-scale', "$ResScale") }
    $argList += @('--denoiser', $Denoiser)
    if ($AnimatedSeed) { $argList += '--animated-seed' }
    if ($GpuCompositor) { $argList += '--gpu-compositor' }
    Write-Host "[render_pool] Running smoke test frames=$smokeFrames ..."
    & $BlenderExe @argList
    if ($LASTEXITCODE -ne 0) { throw "Smoke test failed with exit code $LASTEXITCODE" }
    if (Test-Path -LiteralPath $reportPath) {
        Get-Content -Raw -Encoding UTF8 -LiteralPath $reportPath
    }
    exit 0
}

# Mode 2: Auto-Benchmark
if ($Benchmark) {
    $bEnd = [math]::Min($EndFrame, $StartFrame + $BenchFrames - 1)
    $benchRoot = Join-Path $OutDir '_benchmark_tmp'
    $results = @()
    $totalThreads = $cpuThreads
    try {
        foreach ($n in $BenchWorkers) {
            if ($n -lt 1) { continue }
            $th = if ($ThreadsPerWorker -gt 0) { $ThreadsPerWorker } else { [math]::Max(2, [math]::Floor($totalThreads / $n)) }
            $subDir = Join-Path $benchRoot "n_$n"
            if (Test-Path -LiteralPath $subDir) { Remove-Item -LiteralPath $subDir -Recurse -Force }
            Write-Host "`n[BENCH] Testing N=$n workers, -t $th on frames $StartFrame..$bEnd ..."
            $r = Invoke-PoolRun -RunOutDir $subDir -RunStart $StartFrame -RunEnd $bEnd `
                -RunWorkers $n -RunThreads $th -RunStaggerMs $StaggerMs `
                -RunPngComp $PngCompression -RunSamples $Samples -RunResScale $ResScale `
                -RunPriority $Priority -RunAffinity $AffinityMask -CleanZeroByte $true
            $results += $r
            Write-Host ("[BENCH] N={0} (-t {1}): wall={2}s ({3} fpm) steady={4} fpm | GPU busy={5}% pwr={6}W ({7}%) VRAM={8}MiB ok={9}" -f `
                $r.workers, $r.threads_per_worker, $r.wall_s, $r.wall_fpm, $r.steady_fpm, $r.gpu_busy_pct, $r.gpu_power_avg_w, $r.gpu_power_pct, $r.vram_peak_mib, $r.ok)
            if ($r.vram_peak_mib -gt $VramCapMiB) {
                Write-Host "[BENCH] VRAM peak $($r.vram_peak_mib)MiB exceeded cap ${VramCapMiB}MiB; stopping higher-N tests."
                break
            }
        }
    } finally {
        if (Test-Path -LiteralPath $benchRoot) {
            Remove-Item -LiteralPath $benchRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $valid = @($results | Where-Object { $_.ok -and $_.vram_peak_mib -le $VramCapMiB })
    $maxFpm = 0.0
    foreach ($v in $valid) {
        $score = if ($null -ne $v.steady_fpm) { [double]$v.steady_fpm } else { [double]$v.wall_fpm }
        if ($score -gt $maxFpm) { $maxFpm = $score }
    }
    # Pareto tie-breaker: prefer lowest worker count / VRAM within 3% of peak steady throughput
    $best = $valid | Where-Object {
        $score = if ($null -ne $_.steady_fpm) { [double]$_.steady_fpm } else { [double]$_.wall_fpm }
        $score -ge ($maxFpm * 0.97)
    } | Sort-Object -Property workers | Select-Object -First 1
    if (-not $best) { $best = $results | Select-Object -First 1 }
    $profile = [ordered]@{
        generated_at = (Get-Date -Format o)
        blend_file = $BlendFile
        bench_frames = "$StartFrame..$bEnd"
        vram_cap_mib = $VramCapMiB
        recommended = [ordered]@{
            workers = $best.workers
            threads_per_worker = $best.threads_per_worker
            affinity_mask = $best.affinity_mask
            png_compression = $PngCompression
            steady_fpm = $best.steady_fpm
            wall_fpm = $best.wall_fpm
            gpu_power_avg_w = $best.gpu_power_avg_w
            vram_peak_mib = $best.vram_peak_mib
        }
        trials = $results
    }
    $profPath = Join-Path $OutDir 'render_profile.json'
    [IO.File]::WriteAllText($profPath, ($profile | ConvertTo-Json -Depth 6), $utf8)
    Write-Host "`n[BENCH] Saved profile -> $profPath"
    Write-Host ($profile | ConvertTo-Json -Depth 6)
    exit 0
}

# Mode 3: Production Render Pool
$profilePath = Join-Path $OutDir 'render_profile.json'
if ($Workers -le 0) {
    if (Test-Path -LiteralPath $profilePath) {
        try {
            $prof = Get-Content -Raw -Encoding UTF8 -LiteralPath $profilePath | ConvertFrom-Json
            $Workers = [int]$prof.recommended.workers
            if ($ThreadsPerWorker -le 0 -and $prof.recommended.threads_per_worker) {
                $ThreadsPerWorker = [int]$prof.recommended.threads_per_worker
            }
            Write-Host "[render_pool] Loaded render_profile.json -> Workers=$Workers, ThreadsPerWorker=$ThreadsPerWorker"
        } catch { $Workers = 3 }
    } else {
        $Workers = 3
    }
}
$totalThreads = $cpuThreads
if ($ThreadsPerWorker -le 0) {
    $ThreadsPerWorker = [math]::Max(2, [math]::Floor($totalThreads / $Workers))
}

$summary = Invoke-PoolRun -RunOutDir $FramesDir -RunStart $StartFrame -RunEnd $EndFrame `
    -RunWorkers $Workers -RunThreads $ThreadsPerWorker -RunStaggerMs $StaggerMs `
    -RunPngComp $PngCompression -RunSamples $Samples -RunResScale $ResScale `
    -RunPriority $Priority -RunAffinity $AffinityMask -CleanZeroByte $CleanStalePlaceholders

$summaryPath = Join-Path $OutDir 'render_summary.json'
[IO.File]::WriteAllText($summaryPath, ($summary | ConvertTo-Json -Depth 5), $utf8)
Write-Host ("[render_pool] SUMMARY: {0}/{1} frames in {2}s (wall {3}s/f, steady {4}s/f) | GPU busy={5}% pwr={6}W ({7}%) VRAM={8}MiB" -f `
    $summary.frames_done, $summary.frames_expected, $summary.wall_s, $summary.wall_sec_per_frame, $summary.steady_sec_per_frame, `
    $summary.gpu_busy_pct, $summary.gpu_power_avg_w, $summary.gpu_power_pct, $summary.vram_peak_mib)

if (-not $summary.ok) {
    throw "Render pool incomplete or worker error: frames=$($summary.frames_done)/$($summary.frames_expected), bad_exits=$($summary.bad_exits -join ',')"
}

# Optional native Windows FFmpeg NVENC mux (zero WSL/9P overhead)
if ($MuxOutput) {
    $ff = (Get-Command ffmpeg.exe -ErrorAction SilentlyContinue).Source
    if (-not $ff) { throw "ffmpeg.exe not found on PATH" }
    $ffArgs = @('-y', '-start_number', "$StartFrame", '-framerate', "$Fps", '-i', (Join-Path $FramesDir 'frame_%04d.png'))
    if ($AudioFile) {
        if ($AudioStart) { $ffArgs += @('-ss', $AudioStart) }
        if ($AudioDuration) { $ffArgs += @('-t', $AudioDuration) }
        $ffArgs += @('-i', $AudioFile, '-map', '0:v:0', '-map', '1:a:0')
    }
    $ffArgs += @(
        '-c:v', 'h264_nvenc', '-preset', 'p5', '-rc', 'vbr', '-cq', '18', '-b:v', '22M', '-maxrate', '32M',
        '-pix_fmt', 'yuv420p', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709'
    )
    if ($AudioFile) { $ffArgs += @('-c:a', 'aac', '-b:a', '320k', '-shortest') }
    $ffArgs += @('-movflags', '+faststart', $MuxOutput)
    Write-Host "[render_pool] Muxing natively via $ff -> $MuxOutput"
    $mt0 = Get-Date
    & $ff @ffArgs
    if ($LASTEXITCODE -ne 0) { throw "ffmpeg NVENC mux failed with exit code $LASTEXITCODE" }
    $mdt = [math]::Round(((Get-Date) - $mt0).TotalSeconds, 2)
    Write-Host "[render_pool] Native NVENC mux DONE in ${mdt}s -> $MuxOutput"
}
