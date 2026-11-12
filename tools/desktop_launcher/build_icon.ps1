# Render the existing browser favicon (cyan rounded square, white Arial P).
Add-Type -AssemblyName System.Drawing
$images = @()
foreach ($size in @(16,24,32,48,64,128,256)) {
    $scale = 16
    $bitmap = New-Object Drawing.Bitmap(512,512)
    $g = [Drawing.Graphics]::FromImage($bitmap)
    $g.SmoothingMode = 'AntiAlias'
    $path = New-Object Drawing.Drawing2D.GraphicsPath
    $diameter = 12 * $scale
    $path.AddArc(0,0,$diameter,$diameter,180,90)
    $path.AddArc(512-$diameter,0,$diameter,$diameter,270,90)
    $path.AddArc(512-$diameter,512-$diameter,$diameter,$diameter,0,90)
    $path.AddArc(0,512-$diameter,$diameter,$diameter,90,90)
    $path.CloseFigure()
    $brush = New-Object Drawing.SolidBrush([Drawing.ColorTranslator]::FromHtml('#4fc3f7'))
    $g.FillPath($brush,$path)
    $letter = New-Object Drawing.Drawing2D.GraphicsPath
    $font = New-Object Drawing.FontFamily('Arial')
    $letter.AddString('P',$font,0,18*$scale,[Drawing.PointF]::new(0,0),[Drawing.StringFormat]::GenericTypographic)
    $bounds = $letter.GetBounds()
    $matrix = New-Object Drawing.Drawing2D.Matrix
    $matrix.Translate(16*$scale-($bounds.X+$bounds.Width/2),23*$scale-($bounds.Y+$bounds.Height))
    $letter.Transform($matrix)
    $g.FillPath([Drawing.Brushes]::White,$letter)
    $result = New-Object Drawing.Bitmap($size,$size)
    $small = [Drawing.Graphics]::FromImage($result)
    $small.InterpolationMode = 'HighQualityBicubic'
    $small.DrawImage($bitmap,0,0,$size,$size)
    $stream = New-Object IO.MemoryStream
    $result.Save($stream,[Drawing.Imaging.ImageFormat]::Bmp)
    $bmp = $stream.ToArray()
    $pixelOffset = [BitConverter]::ToInt32($bmp,10)
    $pixels = 4*$size*$size
    $maskStride = [int]([Math]::Floor(($size+31)/32))*4
    $dib = New-Object byte[] (40+$pixels+$maskStride*$size)
    [Array]::Copy($bmp,14,$dib,0,40)
    [Array]::Copy([BitConverter]::GetBytes([int]($size*2)),0,$dib,8,4)
    [Array]::Copy([BitConverter]::GetBytes([int]($pixels+$maskStride*$size)),0,$dib,20,4)
    [Array]::Copy($bmp,$pixelOffset,$dib,40,$pixels)
    for($y=0;$y -lt $size;$y++) { for($x=0;$x -lt $size;$x++) {
        if($dib[40+($y*$size+$x)*4+3] -eq 0) {
            $index=40+$pixels+$y*$maskStride+[int][Math]::Floor($x/8)
            $dib[$index]=$dib[$index] -bor (128 -shr ($x%8))
        }
    } }
    $images += ,@($size,$dib)
    foreach ($object in @($stream,$small,$result,$matrix,$font,$letter,$brush,$path,$g,$bitmap)) { $object.Dispose() }
}
$file = [IO.File]::Create((Join-Path $PSScriptRoot 'perfcollect.ico'))
$writer = New-Object IO.BinaryWriter($file)
try {
    $writer.Write([uint16]0); $writer.Write([uint16]1); $writer.Write([uint16]$images.Count)
    $offset = 6 + 16*$images.Count
    foreach ($image in $images) {
        $dimension = if ($image[0] -eq 256) {0} else {$image[0]}
        $writer.Write([byte]$dimension); $writer.Write([byte]$dimension)
        $writer.Write([uint16]0); $writer.Write([uint16]1); $writer.Write([uint16]32)
        $writer.Write([uint32]$image[1].Length); $writer.Write([uint32]$offset)
        $offset += $image[1].Length
    }
    foreach ($image in $images) { $writer.Write([byte[]]$image[1]) }
} finally { $writer.Dispose(); $file.Dispose() }
