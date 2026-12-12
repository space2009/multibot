# 生成应用图标：深色圆角底 + 白色 MB，输出单尺寸 PNG 压缩的 ICO。
# 单文件 256x256 的 PNG-ICO 在 Windows 10/11 上是合法的，NSIS 和资源管理器都认。

Add-Type -AssemblyName System.Drawing

$root = Split-Path -Parent $PSScriptRoot
$outDir = Join-Path $root 'src-tauri\icons'
New-Item -ItemType Directory -Force -Path $outDir | Out-Null

$size = 256
$bmp = New-Object System.Drawing.Bitmap $size, $size
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
$g.Clear([System.Drawing.Color]::Transparent)

# 圆角矩形
$radius = 52
$path = New-Object System.Drawing.Drawing2D.GraphicsPath
$path.AddArc(0, 0, $radius, $radius, 180, 90)
$path.AddArc($size - $radius, 0, $radius, $radius, 270, 90)
$path.AddArc($size - $radius, $size - $radius, $radius, $radius, 0, 90)
$path.AddArc(0, $size - $radius, $radius, $radius, 90, 90)
$path.CloseFigure()

$bg = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
    (New-Object System.Drawing.Point 0, 0),
    (New-Object System.Drawing.Point $size, $size),
    [System.Drawing.Color]::FromArgb(255, 34, 48, 74),
    [System.Drawing.Color]::FromArgb(255, 18, 22, 30))
$g.FillPath($bg, $path)

$font = New-Object System.Drawing.Font('Segoe UI', 94, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
$fmt = New-Object System.Drawing.StringFormat
$fmt.Alignment = [System.Drawing.StringAlignment]::Center
$fmt.LineAlignment = [System.Drawing.StringAlignment]::Center
$rect = New-Object System.Drawing.RectangleF 0, 0, $size, $size
$white = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 240, 245, 255))
$g.DrawString('MB', $font, $white, $rect, $fmt)

$g.Dispose()
$pngPath = Join-Path $outDir 'icon.png'
$bmp.Save($pngPath, [System.Drawing.Imaging.ImageFormat]::Png)
$bmp.Dispose()

# 把 PNG 包成 ICO（header 6 字节 + 目录项 16 字节 + PNG 数据）
$png = [System.IO.File]::ReadAllBytes($pngPath)

# 手拼字节：ICO 目录项 22 字节（6 头 + 16 项），后面直接跟 PNG 数据
$header = New-Object byte[] 22
[Array]::Clear($header, 0, $header.Length)
$header[2] = 1                  # type = icon
$header[4] = 1                  # count = 1
$header[6] = 0                  # width 0 表示 256
$header[7] = 0                  # height 0 表示 256
$header[10] = 1                 # color planes = 1
$header[12] = 32                # bpp = 32
[BitConverter]::GetBytes([UInt32]$png.Length).CopyTo($header, 14)
[BitConverter]::GetBytes([UInt32]22).CopyTo($header, 18)

$ico = New-Object byte[] ($header.Length + $png.Length)
[Array]::Copy($header, 0, $ico, 0, $header.Length)
[Array]::Copy($png, 0, $ico, $header.Length, $png.Length)
[System.IO.File]::WriteAllBytes((Join-Path $outDir 'icon.ico'), $ico)

"icon.ico 已生成：" + (Join-Path $outDir 'icon.ico')