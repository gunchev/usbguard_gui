#!/bin/bash
# setup.sh DESKTOP: log the user "tester" in at boot and start the observers.  Runs as root in the VM.
set -e
case $1 in
  gnome)
    printf '[daemon]\nAutomaticLoginEnable=True\nAutomaticLogin=tester\n' > /etc/gdm/custom.conf
    mkdir -p /etc/dconf/db/local.d /etc/dconf/profile
    printf 'user-db:user\nsystem-db:local\n' > /etc/dconf/profile/user
    cat > /etc/dconf/db/local.d/00-vmtest <<'DCONF'
[org/gnome/shell]
enabled-extensions=['appindicatorsupport@rgcjonas.gmail.com']
welcome-dialog-last-shown-version='99'
[org/gnome/desktop/interface]
enable-animations=false
DCONF
    dconf update
    systemctl enable gdm ;;
  xfce)
    mkdir -p /etc/lightdm/lightdm.conf.d
    printf '[Seat:*]\nautologin-user=tester\nautologin-session=xfce\n' > /etc/lightdm/lightdm.conf.d/50-vmtest.conf
    systemctl enable lightdm ;;
  lxqt)
    mkdir -p /etc/sddm.conf.d
    printf '[Autologin]\nUser=tester\nSession=lxqt-wayland\n' > /etc/sddm.conf.d/vmtest.conf
    systemctl enable sddm ;;
esac
systemctl set-default graphical.target
# A clock that is corrected during a test would put the log lines of the host and the VM in the wrong order.
systemctl disable --now chronyd

cat > /etc/systemd/system/vmtest-root.service <<'UNIT'
[Unit]
Description=Log USB devices and keys for the VM tests
[Service]
ExecStartPre=/usr/bin/rm -f /var/log/vmtest-root.log
ExecStart=/usr/bin/python3 /opt/guest/observe_root.py
[Install]
WantedBy=multi-user.target
UNIT
systemctl enable vmtest-root

grep -q USBGUARD_GUI_LOG /etc/environment || echo 'USBGUARD_GUI_LOG=DEBUG' >> /etc/environment
autostart=/home/tester/.config/autostart
mkdir -p $autostart
# The same file as the package's, with the log in a place that is the same on each desktop.
sed 's|^Exec=.*|Exec=sh -c "exec usbguard_gui >> /tmp/vmtest-app.log 2>\&1"|' \
  /etc/xdg/autostart/usbguard_gui.desktop > $autostart/usbguard_gui.desktop
printf '[Desktop Entry]\nType=Application\nName=observer\nExec=python3 /opt/guest/observe_session.py\n' \
  > $autostart/vmtest.desktop
touch /home/tester/.config/gnome-initial-setup-done
chown -R tester: /home/tester/.config
