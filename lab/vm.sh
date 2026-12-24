#!/bin/sh
# Lab only: an empty Ubuntu server to test setup.sh on. Needs qemu, /dev/kvm and genisoimage; no root.
#   sh lab/vm.sh up 24.04          download the cloud image once, boot a fresh server, wait for SSH
#   sh lab/vm.sh ssh 24.04 [CMD]   log in, or run one command
#   sh lab/vm.sh put 24.04         copy the committed tree to ~/netops on it, without this lab's own settings
#   sh lab/vm.sh reboot 24.04
#   sh lab/vm.sh down 24.04        stop and delete it
# The server reaches whatever this host reaches, so also the lab switches. VM_DIR: where disks go (default ~/netops-vms).
# VM_PROXY=3128 sh lab/vm.sh up ...   a server without internet: only this host's port 3128, as http://10.0.2.100:3128.
#   A proxy that also inspects TLS, like many companies have:
#   docker run -d --name lab-proxy -p 127.0.0.1:3128:8080 mitmproxy/mitmproxy mitmdump --set stream_large_bodies=1m
set -eu
cd "$(dirname "$0")/.."
verb=${1:?up|ssh|put|reboot|down} version=${2:?24.04 or 26.04}
shift 2
case $version in 24.04) port=22240 ;; 26.04) port=22260 ;; *) echo '24.04 or 26.04' >&2; exit 2 ;; esac
root=${VM_DIR:-$HOME/netops-vms}
dir=$root/$version key=$root/key
image=$root/ubuntu-$version-server-cloudimg-amd64.img
on() {
  ssh -i "$key" -p "$port" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    -o ConnectTimeout=5 -o ServerAliveInterval=30 netadmin@127.0.0.1 "$@"
}
boot() {
  only=
  [ ! -s "$dir/proxy" ] || only=",restrict=on,guestfwd=tcp:10.0.2.100:3128-cmd:nc 127.0.0.1 $(cat "$dir/proxy")"
  qemu-system-x86_64 -name "netops-$version" -enable-kvm -cpu host -smp 6 -m 20480 -display none -daemonize \
    -pidfile "$dir/pid" -serial "file:$dir/console.log" \
    -drive "file=$dir/disk.qcow2,if=virtio,discard=unmap" -drive "file=$dir/seed.iso,if=virtio,media=cdrom" \
    -nic "user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$port-:22,hostfwd=tcp:127.0.0.1:$((port + 1))-:8001$only"
}
answers() {
  tries=0
  until on true 2> /dev/null; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || { echo "no SSH after 5 minutes: $dir/console.log" >&2; exit 1; }
    sleep 5
  done
}
halt() {
  [ -s "$dir/pid" ] || return 0
  pid=$(cat "$dir/pid")
  kill "$pid" 2> /dev/null || return 0
  while kill -0 "$pid" 2> /dev/null; do sleep 1; done
}
case $verb in
  up)
    [ ! -e "$dir" ] || { echo "$dir exists; use down first" >&2; exit 1; }
    mkdir -p "$dir"
    [ -s "$key" ] || ssh-keygen -q -t ed25519 -N '' -f "$key"
    if [ ! -s "$image" ]; then
      site=https://cloud-images.ubuntu.com/releases/$version/release
      curl -fsSL -o "$image.new" "$site/$(basename "$image")"
      want=$(curl -fsSL "$site/SHA256SUMS" | awk -v f="*$(basename "$image")" '$2 == f {print $1}')
      echo "$want  $image.new" | sha256sum -c --quiet
      mv "$image.new" "$image"
    fi
    qemu-img create -q -f qcow2 -b "$image" -F qcow2 "$dir/disk.qcow2" 100G
    printf 'instance-id: netops-%s\nlocal-hostname: netops\n' "$version" > "$dir/meta-data"
    cat > "$dir/user-data" <<EOF
#cloud-config
users:
  - name: netadmin
    groups: [sudo]
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys: ["$(cat "$key.pub")"]
EOF
    genisoimage -quiet -output "$dir/seed.iso" -volid cidata -joliet -rock "$dir/user-data" "$dir/meta-data"
    printf '%s' "${VM_PROXY:-}" > "$dir/proxy"
    boot
    answers
    on 'cloud-init status --wait > /dev/null; . /etc/os-release; echo "$PRETTY_NAME, $(nproc) CPUs, $(free -g | awk "/Mem/{print \$2}") GB"' ;;
  ssh) on "$@" ;;
  put) git archive HEAD -- . ':!inventory/onboarding.yml' ':!automation/access.yml' | on 'mkdir -p netops && tar -xmf - -C netops' ;;
  reboot)
    on sudo systemctl reboot 2> /dev/null || true
    sleep 15
    answers ;;
  down) halt; rm -rf "$dir" ;;
  *) echo 'up | ssh | put | reboot | down' >&2; exit 2 ;;
esac
