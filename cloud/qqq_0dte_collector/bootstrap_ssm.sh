#!/usr/bin/env bash
set -euo pipefail

if systemctl list-unit-files 2>/dev/null | grep -q 'amazon-ssm-agent'; then
  sudo systemctl enable --now amazon-ssm-agent
elif command -v snap >/dev/null 2>&1 && snap list amazon-ssm-agent >/dev/null 2>&1; then
  sudo snap start amazon-ssm-agent
else
  sudo snap install amazon-ssm-agent --classic
  sudo snap start amazon-ssm-agent
fi

sudo systemctl status amazon-ssm-agent --no-pager 2>/dev/null || snap services amazon-ssm-agent
