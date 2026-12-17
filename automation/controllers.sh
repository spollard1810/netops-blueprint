#!/bin/bash
set -euo pipefail
umask 077
cd /srv/netops
unset KUBECONFIG K3S_URL K3S_TOKEN
k() { /usr/local/bin/k3s kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml "$@"; }
secret() {
  if ! test -s "state/$1"; then openssl rand -hex 32 | tr -d '\n' > "state/$1"; fi
  if ! k -n awx get secret "$2" >/dev/null 2>&1; then
    k -n awx create secret generic "$2" --from-file="$3=state/$1"
  fi
}
case ${1:?} in
  status)
    k get pods -A
    # The operator clears its transient Successful condition on each reconcile.
    # Check the actual serving deployments instead, including the task executor.
    for name in awx-operator-controller-manager network-web network-task; do
      k -n awx rollout status "deployment/$name" --timeout=180s
      k -n awx wait --for=condition=Available "deployment/$name" --timeout=60s
    done
    k -n argocd rollout status deployment/argocd-server --timeout=180s
    exit ;;
  stop)
    systemctl stop netops-awx-forward netops-argo-forward
    if systemctl is-active --quiet k3s; then
      k -n awx scale deployment/awx-operator-controller-manager --replicas=0
      k -n awx rollout status deployment/awx-operator-controller-manager --timeout=90s
      k -n awx scale deployment/network-task deployment/network-web --replicas=0
      for component in network-task network-web; do
        k -n awx wait --for=delete pod -l app.kubernetes.io/name=$component --timeout=180s
      done
      k -n awx scale statefulset/network-postgres-15 --replicas=0
      k -n awx wait --for=delete pod/network-postgres-15-0 --timeout=180s
      systemctl stop k3s
    fi
    exit ;;
  start)
    systemctl start k3s
    k wait --for=condition=Ready node --all --timeout=180s
    k -n awx scale statefulset/network-postgres-15 --replicas=1
    k -n awx rollout status statefulset/network-postgres-15 --timeout=300s
    k -n awx scale deployment/network-task deployment/network-web deployment/awx-operator-controller-manager --replicas=1
    for component in network-task network-web awx-operator-controller-manager; do
      k -n awx rollout status deployment/$component --timeout=360s
    done
    k -n argocd rollout status deployment/argocd-server --timeout=300s
    systemctl start netops-awx-forward netops-argo-forward
    curl --noproxy '*' -fsS --retry 40 --retry-all-errors --retry-delay 2 --max-time 5 http://127.0.0.1:18084/api/v2/ping/ >/dev/null
    exit ;;
  install) ;;
  *) exit 2 ;;
esac
if ! test -e state/controller-install; then
  for p in /etc/rancher/k3s /var/lib/rancher/k3s /usr/local/bin/k3s /etc/systemd/system/k3s.service; do
    test ! -e "$p" || { echo "Refusing existing K3s: $p" >&2; exit 1; }
  done
  touch state/controller-install
fi
if ! test -f state/k3s-installed; then
  input=offline
  if ! test -d offline; then
    input=state/download
    mkdir -p "$input"
    for file in k3s k3s-airgap-images-amd64.tar.zst; do
      curl -fsSL "https://github.com/k3s-io/k3s/releases/download/v1.34.6%2Bk3s1/$file" -o "$input/$file"
    done
  fi
  (cd "$input"; sha256sum -c /srv/netops/deploy/appliance/k3s.sha256)
  install -m 755 "$input/k3s" /usr/local/bin/k3s
  install -Dm600 deploy/k8s/k3s.yaml /etc/rancher/k3s/config.yaml
  # Air-gapped hosts may have only an IPv6 default route despite a usable IPv4 NIC.
  nic=$(ip -4 route show default | awk 'NR==1 {print $5}')
  if [[ -z $nic ]]; then
    mapfile -t interfaces < <(ip -o -4 addr show scope global | awk '$2 !~ /^(docker|br-|veth|cni|flannel)/ {print $2}' | sort -u)
    [[ ${#interfaces[@]} == 1 ]] || { echo 'An unambiguous IPv4 management interface is required.' >&2; exit 1; }
    nic=${interfaces[0]}
  fi
  node_ip=$(ip -o -4 addr show dev "$nic" scope global | awk 'NR==1 {split($4, a, "/");print a[1]}')
  [[ -n $node_ip && $nic =~ ^[a-zA-Z0-9_.-]+$ ]] || exit 1
  printf '\nnode-ip: %s\nflannel-iface: %s\ncluster-cidr: 10.42.0.0/16\nservice-cidr: 10.43.0.0/16\n' "$node_ip" "$nic" >> /etc/rancher/k3s/config.yaml
  install -Dm600 "$input/k3s-airgap-images-amd64.tar.zst" /var/lib/rancher/k3s/agent/images/k3s-airgap-images-amd64.tar.zst
  touch /var/lib/rancher/k3s/agent/images/.cache.json
  cat > /etc/systemd/system/k3s.service <<'UNIT'
[Unit]
Description=Dedicated NetOps K3s server
After=network-online.target docker.service
Wants=network-online.target
[Service]
Type=notify
Delegate=yes
Restart=on-failure
TimeoutStartSec=480
LimitNOFILE=1048576
TasksMax=infinity
ExecStart=/usr/local/bin/k3s server
[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now k3s
  touch state/k3s-installed
fi
systemctl start k3s
k wait --for=create "node/$(hostname -s)" --timeout=180s
k wait --for=condition=Ready node --all --timeout=180s
if ! test -f state/loaded-controllers; then
  if test -d offline; then
    zstdcat offline/controllers.tar.zst | k3s ctr images import --platform linux/amd64 --digests - >/dev/null
  else
    while read -r tag digest; do
      case "$tag" in redis:*) tag=docker.io/library/$tag;; esac
      k3s ctr images pull "${tag%:*}@$digest" >/dev/null
      k3s ctr images tag --force "${tag%:*}@$digest" "$tag"
    done < deploy/appliance/controllers.lock
  fi
  zstdcat manifests/ee.tar.zst | k3s ctr images import --platform linux/amd64 --digests - >/dev/null
  k3s ctr images list > state/image-index
  awk '$1=="netops.local/ee:0.5.0-rc1" && $3=="sha256:c93716339ed241258ce28382f0e7dfe269d5d92c46520010954e8b2fa1908be6" {found=1} END {exit !found}' state/image-index
  while read -r tag digest; do
    case "$tag" in redis:*) tag=docker.io/library/$tag;; esac
    awk -v ref="$tag" -v hash="$digest" '$1==ref && $3==hash {found=1} END {exit !found}' state/image-index || { echo "Controller image mismatch: $tag"; exit 1; }
    if test -d offline; then
      # CRI resolves a manifest digest by canonical repo@digest, not the imported tag.
      k3s ctr images tag --force "$tag" "${tag%:*}@$digest" >/dev/null
    fi
  done < deploy/appliance/controllers.lock
  touch state/loaded-controllers
fi
for ns in awx argocd; do k get ns "$ns" >/dev/null 2>&1 || k create ns "$ns"; done
secret awx.password network-admin password
secret awx.secret network-secret-key secret_key
for part in operator argo; do
  # Argo upstream defaults to Always even for preloaded, locked versions.
  sed 's/imagePullPolicy: Always$/imagePullPolicy: IfNotPresent/' "manifests/$part.yaml" | k apply --server-side -f - >/dev/null
done
k wait --for=condition=Established crd/awxs.awx.ansible.com --timeout=90s
k -n awx rollout status deployment/awx-operator-controller-manager --timeout=300s
k apply -f deploy/appliance/machine-service.yaml
k -n awx create configmap netops-automation --from-file=automation/reconcile.yml --from-file=automation/reconcile.py --dry-run=client -o yaml | k apply -f -
k patch --local -f manifests/awx.yaml --type merge --patch-file deploy/appliance/awx-project.yaml -o yaml | k apply -f -
k -n argocd rollout status deployment/argocd-server --timeout=300s
k -n awx wait --for=condition=Successful awx/network --timeout=900s
for name in awx argo; do
  target='awx port-forward service/network-service 18084:80'
  if test "$name" = argo; then target='argocd port-forward service/argocd-server 18443:443'; fi
  cat > "/etc/systemd/system/netops-$name-forward.service" <<UNIT
[Unit]
Description=Loopback-only $name console
After=k3s.service
Requires=k3s.service
StartLimitIntervalSec=0
[Service]
ExecStart=/usr/local/bin/k3s kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml -n $target --address=127.0.0.1
Restart=always
RestartSec=8
[Install]
WantedBy=multi-user.target
UNIT
done
systemctl daemon-reload
systemctl enable --now netops-awx-forward netops-argo-forward
curl --noproxy '*' -fsS --retry 35 --retry-all-errors --retry-delay 2 --max-time 5 http://127.0.0.1:18084/api/v2/ping/ >/dev/null
if ! test -s state/argo.password; then
  k -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d > state/argo.password
  test -s state/argo.password
fi
