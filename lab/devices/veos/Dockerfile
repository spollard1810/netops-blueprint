# Lab only: one Arista vEOS switch per container, booted under KVM with QEMU.
# The vEOS image is NOT in this image or in Git: mount the reviewed image directory at /images
# (hda.qcow2 + cdrom.iso from the vEOS tgz). The container's IP on the management network is the
# switch's management address (SSH 22, SNMP 161/udp forwarded into Management1).
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends qemu-system-x86 qemu-utils e2fsprogs \
 && rm -rf /var/lib/apt/lists/*
COPY --chmod=0755 entrypoint.sh /usr/local/bin/veos
ENTRYPOINT ["/usr/local/bin/veos"]
