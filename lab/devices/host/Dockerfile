# Lab only: a minimal Linux end host with one Ethernet port (data0) cabled to a lab switch port. The cable is the
# same UDP tunnel the vEOS switches use (one Ethernet frame per datagram), bridged to a TAP interface by socat.
# Use it to generate real traffic, ARP and MAC entries: `docker exec -it lab-host-user1 ping 192.168.110.11`.
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends socat iproute2 iputils-ping \
 && rm -rf /var/lib/apt/lists/*
COPY --chmod=0755 entrypoint.sh /usr/local/bin/lab-host
ENTRYPOINT ["/usr/local/bin/lab-host"]
