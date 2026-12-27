param([string]$InputPath,[string]$OutputPath)
$ErrorActionPreference='Stop'
$word=$null
$doc=$null
try {
  $word=New-Object -ComObject Word.Application
  $word.Visible=$false
  $word.DisplayAlerts=0
  $word.AutomationSecurity=3
  $doc=$word.Documents.Open($InputPath,$false,$true,$false,'','','', '', '', '', '', $false)
  [IO.File]::WriteAllText($OutputPath,$doc.Content.Text,[Text.UTF8Encoding]::new($false))
} finally {
  if($doc){$doc.Close(0);[void][Runtime.InteropServices.Marshal]::ReleaseComObject($doc)}
  if($word){$word.Quit();[void][Runtime.InteropServices.Marshal]::ReleaseComObject($word)}
}

