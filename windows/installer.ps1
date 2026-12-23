# Installe Snipe-Rugg dans son dossier, sans droits d'administrateur :
# trouve Python (ou l'installe depuis python.org), crée .venv, pose un raccourci sur le Bureau.
param([switch]$SansRaccourci, [switch]$SansOuvrir, [switch]$IgnorerPython)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # l'affichage de la progression ralentit beaucoup le téléchargement
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$Dossier = Split-Path -Parent $PSScriptRoot
$PythonVersion = "3.13.9"

function Dire($texte) { Write-Host "  $texte" }

# Le chemin d'un Python 3.12 à 3.14 en 64 bits, ou rien.
function Tester($commande, $arguments) {
    try {
        $code = "import sys; print(sys.executable if (3, 12) <= sys.version_info[:2] <= (3, 14) and sys.maxsize > 2**32 else '')"
        $chemin = & $commande @arguments -c $code 2>$null
        if ($LASTEXITCODE -eq 0 -and $chemin) { return "$chemin".Trim() }
    } catch { }
}

function TrouverPython {
    $essais = @()
    if (-not $IgnorerPython) {
        $essais += , @("py", @("-3.13")), @("py", @("-3.12")), @("py", @("-3.14")), @("python", @())
    }
    foreach ($version in "313", "312", "314") {
        $essais += , @("$env:LOCALAPPDATA\Programs\Python\Python$version\python.exe", @())
    }
    foreach ($essai in $essais) {
        $trouve = Tester $essai[0] $essai[1]
        if ($trouve) { return $trouve }
    }
}

function InstallerPython {
    $adresse = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe"
    $fichier = Join-Path $env:TEMP "python-$PythonVersion-amd64.exe"
    Dire "Python n'est pas installé : téléchargement de Python $PythonVersion depuis python.org..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest $adresse -OutFile $fichier -UseBasicParsing
    $signature = Get-AuthenticodeSignature $fichier
    if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch "Python Software Foundation") {
        throw "Le fichier téléchargé n'est pas signé par la Python Software Foundation : il n'a pas été lancé."
    }
    Dire "Installation de Python, pour ton compte seulement..."
    $options = "/quiet InstallAllUsers=0 PrependPath=0 Include_launcher=0 Include_test=0 Include_doc=0 Shortcuts=0"
    $fin = Start-Process $fichier -ArgumentList $options -Wait -PassThru
    Remove-Item $fichier -ErrorAction SilentlyContinue
    if ($fin.ExitCode -notin 0, 3010) { throw "L'installation de Python a échoué (code $($fin.ExitCode))." }
}

# Les programmes écrivent aussi leurs avertissements sur la sortie d'erreur : seul leur code compte.
function Lancer($programme, $arguments, $echec) {
    $ErrorActionPreference = "Continue"
    & $programme @arguments 2>&1 | ForEach-Object { "$_" } | Out-File $Journal -Append -Encoding utf8
    if ($LASTEXITCODE -ne 0) { throw "$echec Les détails sont dans $Journal." }
}

try {
    Set-Location $Dossier
    $Journal = Join-Path $Dossier "installation.log"
    "Installation du $(Get-Date)" | Out-File $Journal -Encoding utf8
    Write-Host ""
    Dire "Installation de Snipe-Rugg dans $Dossier"
    $venv = Join-Path $Dossier ".venv\Scripts\python.exe"

    if (-not (Tester $venv @())) {
        $python = TrouverPython
        if (-not $python) { InstallerPython; $python = TrouverPython }
        if (-not $python) { throw "Python reste introuvable. Installe-le depuis https://www.python.org/downloads/ puis relance Installer.bat." }
        Dire "Python : $python"
        Lancer $python @("-m", "venv", "--clear", (Join-Path $Dossier ".venv")) "L'environnement n'a pas pu être créé."
    }

    Dire "Téléchargement des composants, une à cinq minutes..."
    Lancer $venv @("-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade", $Dossier) "Les composants n'ont pas pu être installés. Vérifie ta connexion et ferme Snipe-Rugg s'il est ouvert."
    Lancer $venv @("-m", "snipe_rugg.cli", "--help") "Le programme ne démarre pas."

    if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }

    if (-not $SansRaccourci) {
        $bureau = [Environment]::GetFolderPath("Desktop")
        $lien = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $bureau "Snipe-Rugg.lnk"))
        $lien.TargetPath = Join-Path $Dossier "Snipe-Rugg.bat"
        $lien.WorkingDirectory = $Dossier
        $lien.WindowStyle = 7  # réduite : seule la fenêtre du radar compte
        $lien.IconLocation = Join-Path $Dossier "windows\snipe-rugg.ico"
        $lien.Save()
        Dire "Un raccourci Snipe-Rugg est sur ton Bureau."
    }
    Write-Host ""
    Dire "C'est installé."
    if (-not $SansOuvrir) {
        Dire "Ouverture de Snipe-Rugg..."
        Start-Process (Join-Path $Dossier "Snipe-Rugg.bat") -WorkingDirectory $Dossier -WindowStyle Minimized
    }
    exit 0
} catch {
    Write-Host ""
    Write-Host "  L'installation n'a pas abouti : $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
