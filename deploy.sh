#!/bin/bash
# Run this script on your DigitalOcean droplet to set up the agent
# Usage: bash deploy.sh YOUR_PUBLIC_COM_SECRET

SECRET=$1
if [ -z "$SECRET" ]; then
  echo "Usage: bash deploy.sh YOUR_SECRET_KEY"
  exit 1
fi

echo "=== Installing dependencies ==="
apt-get update -qq
apt-get install -y python3 python3-pip git

echo "=== Cloning repo ==="
cd /opt
git clone https://github.com/YOUR_GITHUB_USERNAME/spy-agent.git spy_agent
cd spy_agent

echo "=== Installing Python packages ==="
pip3 install -r requirements.txt

echo "=== Configuring service ==="
cp spy-agent.service /etc/systemd/system/spy-agent.service
# Inject the real secret
sed -i "s|PUBLIC_COM_SECRET=CHANGE_ME|PUBLIC_COM_SECRET=$SECRET|g" /etc/systemd/system/spy-agent.service

echo "=== Starting service ==="
systemctl daemon-reload
systemctl enable spy-agent
systemctl start spy-agent

echo ""
echo "=== Done! ==="
systemctl status spy-agent
echo ""
echo "Your webhook URL is: http://$(curl -s ifconfig.me):5000/webhook"
echo "Check logs with: tail -f /var/log/spy_agent.log"
