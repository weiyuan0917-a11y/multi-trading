param(
  [string]$HostName = "54.151.136.106",
  [string]$User = "ubuntu",
  [string]$KeyPath = "D:\AWS\multitrading-qqq-collector.pem"
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$src = Join-Path $root "cloud\qqq_0dte_collector"
$remote = "${User}@${HostName}"

ssh -i $KeyPath $remote "mkdir -p ~/multitrading-collector/systemd"
scp -i $KeyPath "$src\app.py" "${remote}:~/multitrading-collector/app.py"
scp -i $KeyPath "$src\requirements.txt" "${remote}:~/multitrading-collector/requirements.txt"
scp -i $KeyPath "$src\.env.example" "${remote}:~/multitrading-collector/.env.example"
scp -i $KeyPath "$src\README.md" "${remote}:~/multitrading-collector/README.md"
scp -i $KeyPath "$src\setup_public_https.sh" "${remote}:~/multitrading-collector/setup_public_https.sh"
scp -i $KeyPath "$src\bootstrap_ssm.sh" "${remote}:~/multitrading-collector/bootstrap_ssm.sh"
scp -i $KeyPath "$src\systemd\multitrading-qqq-collector.service" "${remote}:~/multitrading-collector/systemd/multitrading-qqq-collector.service"

ssh -i $KeyPath $remote @'
set -e
cd ~/multitrading-collector
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if [ ! -f .env ]; then
  cp .env.example .env
fi
chmod +x setup_public_https.sh bootstrap_ssm.sh
sudo cp ~/multitrading-collector/systemd/multitrading-qqq-collector.service /etc/systemd/system/multitrading-qqq-collector.service
sudo systemctl daemon-reload
echo "DEPLOYED. Edit ~/multitrading-collector/.env, then run:"
echo "sudo systemctl enable --now multitrading-qqq-collector"
'@
