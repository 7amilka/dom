@echo off
echo Opening TCP port 8090 (Home Network Admin) for Private LAN LocalSubnet...
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -Command Remove-NetFirewallRule -DisplayName ''Home Network Admin (TCP 8090)'' -ErrorAction SilentlyContinue; New-NetFirewallRule -DisplayName ''Home Network Admin (TCP 8090)'' -Direction Inbound -Protocol TCP -LocalPort 8090 -RemoteAddress LocalSubnet -Profile Private -Action Allow'"
echo Done! Access restricted to LocalSubnet on Private network.
pause
