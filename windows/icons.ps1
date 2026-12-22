# Convert the project's own application PNG and monochrome SVG to Windows ICO.
param([Parameter(Mandatory)][string]$Destination)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$brand = Join-Path $PSScriptRoot '..\ime\Brand'
$source = [Drawing.Image]::FromFile((Join-Path $brand 'Youxiawen.png'))
# The TSF icon uses a square line drawing, independent of the macOS menu keycap.
[xml]$menu = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'src\YouxiawenInput.svg') -Raw -Encoding UTF8
if ($menu.svg.viewBox -ne '0 0 16 16' -or !$menu.svg.g.polyline -or [double]$menu.svg.g.'stroke-width' -le 0) {
    throw 'Expected a 16x16 stroke-based TSF icon.'
}
function Write-BrandIcon([string]$Name, [bool]$Mono) {
    $sizes = @(16,20,24,32,40,48,64,96,128,256)
    $images = foreach ($size in $sizes) {
        $bitmap = [Drawing.Bitmap]::new($size, $size)
        $graphics = [Drawing.Graphics]::FromImage($bitmap)
        $graphics.SmoothingMode = 'AntiAlias'
        $graphics.InterpolationMode = 'HighQualityBicubic'
        if ($Mono) {
            $scale = [single]($size / 16.0)
            $pen = [Drawing.Pen]::new([Drawing.Color]::Black, [single]($scale * [double]$menu.svg.g.'stroke-width'))
            $pen.StartCap = $pen.EndCap = 'Round'
            $pen.LineJoin = 'Round'
            foreach ($line in $menu.svg.g.polyline) {
                $points = $line.points -split '\s+'
                [Drawing.PointF[]]$coords = for ($i = 0; $i -lt $points.Length; $i += 2) {
                    [Drawing.PointF]::new(([single]$points[$i] * $scale), ([single]$points[$i+1] * $scale))
                }
                $graphics.DrawLines($pen, $coords)
            }
            $pen.Dispose()
        } else {
            $graphics.DrawImage($source, 0, 0, $size, $size)
        }
        $stream = [IO.MemoryStream]::new()
        $bitmap.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
        [PSCustomObject]@{Size=$size; Bytes=$stream.ToArray()}
        $stream.Dispose()
        $graphics.Dispose()
        $bitmap.Dispose()
    }
    $output = [IO.BinaryWriter]::new([IO.File]::Create((Join-Path $Destination $Name)))
    try {
        $output.Write([uint16]0)
        $output.Write([uint16]1)
        $output.Write([uint16]$images.Count)
        $offset = 6 + 16 * $images.Count
        foreach ($image in $images) {
            $output.Write([byte]($image.Size % 256))
            $output.Write([byte]($image.Size % 256))
            $output.Write([uint16]0)
            $output.Write([uint16]1)
            $output.Write([uint16]32)
            $output.Write([uint32]$image.Bytes.Length)
            $output.Write([uint32]$offset)
            $offset += $image.Bytes.Length
        }
        foreach ($image in $images) { $output.Write([byte[]]$image.Bytes) }
    } finally { $output.Dispose() }
}
try {
    Write-BrandIcon 'Application.ico' $false
    Write-BrandIcon 'Input.ico' $true
} finally { $source.Dispose() }
